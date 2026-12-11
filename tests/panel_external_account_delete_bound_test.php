#!/usr/bin/env php
<?php
/**
 * Issue #261 — DAT-4 / ACC-30 step 5: refuse external account delete when bound to a relationship.
 *
 * Run: php tests/panel_external_account_delete_bound_test.php
 */
declare(strict_types=1);

$testBase = dirname(__DIR__);
require_once $testBase . '/web/includes/i18n.php';
initPanelI18n();

if (!function_exists('writeLog')) {
    function writeLog(string $message, ?string $actorLogin = null): void
    {
        // no-op for unit harness
    }
}

require_once $testBase . '/web/includes/relationship_editor.php';

$failures = 0;

function assert_true(bool $cond, string $msg): void
{
    global $failures;
    if (!$cond) {
        echo "FAIL: {$msg}\n";
        $failures++;
    } else {
        echo "OK: {$msg}\n";
    }
}

final class FakeBoundAccountPdo
{
    /** @var array<int, array{id:int,referent_id:int,email:string}> */
    public array $externalAccounts = [];

  /** @var array<int, array{id:int,referent_id:int,external_account_id:int}> */
    public array $clients = [];

    /** @var list<string> */
    public array $executedDeletes = [];

    public ?string $deleteSqlState = null;

    public function __construct(array $accounts, array $clients = [])
    {
        foreach ($accounts as $row) {
            $this->externalAccounts[(int) $row['id']] = [
                'id' => (int) $row['id'],
                'referent_id' => (int) $row['referent_id'],
                'email' => (string) ($row['email'] ?? 'acct' . $row['id'] . '@partner.test'),
            ];
        }
        foreach ($clients as $row) {
            $this->clients[(int) $row['id']] = [
                'id' => (int) $row['id'],
                'referent_id' => (int) $row['referent_id'],
                'external_account_id' => (int) $row['external_account_id'],
            ];
        }
    }

    public function prepare(string $query): FakeBoundAccountStatement
    {
        return new FakeBoundAccountStatement($this, $query);
    }
}

final class FakeBoundAccountStatement
{
    private FakeBoundAccountPdo $pdo;
    private string $query;
    /** @var list<mixed> */
    private array $params = [];
    /** @var mixed */
    private $result = null;
    private int $rowCount = 0;

    public function __construct(FakeBoundAccountPdo $pdo, string $query)
    {
        $this->pdo = $pdo;
        $this->query = $query;
    }

    public function execute($params = null): bool
    {
        $this->params = array_values($params ?? []);
        $sql = strtolower(preg_replace('/\s+/', ' ', trim($this->query)) ?? $this->query);

        if ($sql === 'select id from external_accounts where id = ? and referent_id = ?') {
            $id = (int) ($this->params[0] ?? 0);
            $referentId = (int) ($this->params[1] ?? 0);
            $row = $this->pdo->externalAccounts[$id] ?? null;
            $this->result = ($row !== null && $row['referent_id'] === $referentId)
                ? ['id' => $row['id']]
                : false;

            return true;
        }

        if ($sql === 'select count(*) from clients where external_account_id = ?') {
            $accountId = (int) ($this->params[0] ?? 0);
            $count = 0;
            foreach ($this->pdo->clients as $client) {
                if ($client['external_account_id'] === $accountId) {
                    $count++;
                }
            }
            $this->result = $count;

            return true;
        }

        if ($sql === 'delete from external_accounts where id = ? and referent_id = ?') {
            if ($this->pdo->deleteSqlState !== null) {
                $ex = new PDOException('simulated delete failure', (int) $this->pdo->deleteSqlState);
                $ex->errorInfo = [$this->pdo->deleteSqlState, 1451, 'FK constraint'];
                throw $ex;
            }
            $id = (int) ($this->params[0] ?? 0);
            $referentId = (int) ($this->params[1] ?? 0);
            $this->pdo->executedDeletes[] = "DELETE {$id}/{$referentId}";
            if (isset($this->pdo->externalAccounts[$id])
                && $this->pdo->externalAccounts[$id]['referent_id'] === $referentId
            ) {
                unset($this->pdo->externalAccounts[$id]);
                $this->rowCount = 1;
            } else {
                $this->rowCount = 0;
            }

            return true;
        }

        throw new RuntimeException('Unhandled SQL: ' . $this->query);
    }

    public function fetch($mode = null)
    {
        if (is_int($this->result)) {
            return false;
        }

        return $this->result;
    }

    public function fetchColumn(): int
    {
        return (int) $this->result;
    }

    public function rowCount(): int
    {
        return $this->rowCount;
    }
}

$boundFx = new FakeBoundAccountPdo(
    [
        ['id' => 1, 'referent_id' => 10, 'email' => 'bound@partner.test'],
        ['id' => 2, 'referent_id' => 10, 'email' => 'free@partner.test'],
        ['id' => 3, 'referent_id' => 20, 'email' => 'other@partner.test'],
    ],
    [
        ['id' => 100, 'referent_id' => 10, 'external_account_id' => 1],
    ]
);

assert_true(
    deleteExternalAccountIfUnbound($boundFx, 1, 10) === 'bound',
    'bound account returns bound'
);
assert_true(isset($boundFx->externalAccounts[1]), 'bound account row intact');
assert_true($boundFx->executedDeletes === [], 'bound account: no DELETE executed');

assert_true(
    deleteExternalAccountIfUnbound($boundFx, 2, 10) === 'deleted',
    'unbound account deleted'
);
assert_true(!isset($boundFx->externalAccounts[2]), 'unbound account row removed');
assert_true(isset($boundFx->externalAccounts[1]), 'sibling bound account still present');

assert_true(
    deleteExternalAccountIfUnbound($boundFx, 3, 10) === 'not_found',
    'wrong referent_id yields not_found'
);
assert_true(isset($boundFx->externalAccounts[3]), 'other referent account untouched');

$fkFx = new FakeBoundAccountPdo([['id' => 5, 'referent_id' => 1, 'email' => 'fk@partner.test']]);
$fkFx->deleteSqlState = '23000';
try {
    $fkResult = deleteExternalAccountIfUnbound($fkFx, 5, 1);
    assert_true($fkResult === 'bound', 'PDO 23000 returns bound without escaping');
} catch (Throwable $e) {
    assert_true(false, 'PDO 23000 must not throw: ' . $e->getMessage());
}
assert_true(isset($fkFx->externalAccounts[5]), 'PDO 23000: account row intact after refused delete');

$errFx = new FakeBoundAccountPdo([['id' => 6, 'referent_id' => 1, 'email' => 'err@partner.test']]);
$errFx->deleteSqlState = 'HY000';
try {
    $errResult = deleteExternalAccountIfUnbound($errFx, 6, 1);
    assert_true($errResult === 'error', 'non-23000 PDO returns error without escaping');
} catch (Throwable $e) {
    assert_true(false, 'PDO HY000 must not throw: ' . $e->getMessage());
}
assert_true(isset($errFx->externalAccounts[6]), 'PDO error: account row intact');

foreach (['ru', 'en'] as $locale) {
    setPanelLang($locale);
    foreach (['account.error.delete_bound', 'account.error.delete_failed'] as $key) {
        $msg = __($key);
        assert_true($msg !== $key, "i18n {$locale} {$key} resolves");
        assert_true($msg !== '' && !str_contains($msg, '{'), "i18n {$locale} {$key} non-empty, no raw placeholders");
    }
}

echo $failures === 0
    ? "RESULT: external account delete bound guard OK\n"
    : "RESULT: {$failures} failure(s)\n";
exit($failures > 0 ? 1 : 0);