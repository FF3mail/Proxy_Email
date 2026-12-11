#!/usr/bin/env php
<?php
/**
 * Issue #259 — ACT-8: refuse relationship_delete when clients.active=1.
 *
 * Run: php tests/panel_relationship_delete_enabled_test.php
 */
declare(strict_types=1);

$testBase = dirname(__DIR__);
require_once $testBase . '/web/includes/i18n.php';
initPanelI18n();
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

final class FakeDeleteEnabledPdo
{
    /** @var array<int, array<string, mixed>> */
    public array $clients = [];

    public function __construct(array $clients)
    {
        foreach ($clients as $row) {
            $this->clients[(int) $row['id']] = $row;
        }
    }

    public function prepare(string $query): FakeDeleteEnabledStatement
    {
        return new FakeDeleteEnabledStatement($this, $query);
    }
}

final class FakeDeleteEnabledStatement
{
    private FakeDeleteEnabledPdo $pdo;
    private string $query;
    /** @var list<mixed> */
    private array $params = [];
    /** @var mixed */
    private $result = null;
    private int $rowCount = 0;

    public function __construct(FakeDeleteEnabledPdo $pdo, string $query)
    {
        $this->pdo = $pdo;
        $this->query = $query;
    }

    public function execute($params = null): bool
    {
        $this->params = array_values($params ?? []);
        $sql = strtolower(preg_replace('/\s+/', ' ', trim($this->query)) ?? $this->query);

        if ($sql === 'select id, email, active from clients where id = ? and referent_id = ?') {
            $id = (int) ($this->params[0] ?? 0);
            $referentId = (int) ($this->params[1] ?? 0);
            $row = $this->pdo->clients[$id] ?? null;
            $this->result = ($row !== null && (int) $row['referent_id'] === $referentId)
                ? [
                    'id' => (int) $row['id'],
                    'email' => (string) $row['email'],
                    'active' => (int) $row['active'],
                ]
                : false;

            return true;
        }

        if ($sql === 'delete from clients where id = ? and referent_id = ? and active = 0') {
            $id = (int) ($this->params[0] ?? 0);
            $referentId = (int) ($this->params[1] ?? 0);
            if (isset($this->pdo->clients[$id])
                && (int) $this->pdo->clients[$id]['referent_id'] === $referentId
                && (int) $this->pdo->clients[$id]['active'] === 0
            ) {
                unset($this->pdo->clients[$id]);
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
        return $this->result;
    }

    public function rowCount(): int
    {
        return $this->rowCount;
    }
}

function clientRow(int $id, int $referentId, int $active): array
{
    return [
        'id' => $id,
        'email' => "rel{$id}@partner.test",
        'referent_id' => $referentId,
        'external_client_email' => "rel{$id}@partner.test",
        'local_client_email' => "local{$id}@local.test",
        'local_referent_email' => 'lref@local.test',
        'external_account_id' => 1,
        'local_client_maildir' => "/var/vmail/{$id}/Maildir",
        'active' => $active,
    ];
}

// --- clientRelationshipIsDeletable ---
assert_true(!clientRelationshipIsDeletable(['active' => 1]), 'enabled row is not deletable');
assert_true(clientRelationshipIsDeletable(['active' => 0]), 'disabled row is deletable');
assert_true(!clientRelationshipIsDeletable([]), 'missing active treated as enabled');

$fx = new FakeDeleteEnabledPdo([
    clientRow(7, 1, 1),
    clientRow(8, 1, 0),
]);
$rowEnabled = findClientRelationshipOwnedByReferent($fx, 7, 1);
assert_true($rowEnabled !== null && (int) $rowEnabled['active'] === 1, 'lookup returns active for enabled');
assert_true(!clientRelationshipIsDeletable($rowEnabled), 'handler would refuse enabled relationship');
$none = deleteClientRelationshipRow($fx, 7, 1);
assert_true($none === 0, 'conditional DELETE skips enabled row');
assert_true(isset($fx->clients[7]), 'enabled relationship row intact');

$deletedDisabled = deleteClientRelationshipRow($fx, 8, 1);
assert_true($deletedDisabled === 1, 'disabled relationship deleted');
assert_true(!isset($fx->clients[8]), 'disabled row removed');

// referent enabled does not block delete of disabled relationship
$fxReferentOn = new FakeDeleteEnabledPdo([clientRow(9, 1, 0)]);
assert_true(deleteClientRelationshipRow($fxReferentOn, 9, 1) === 1, 'delete disabled regardless of referent state');

// sibling untouched
$fxSib = new FakeDeleteEnabledPdo([
    clientRow(10, 1, 0),
    clientRow(11, 1, 1),
]);
deleteClientRelationshipRow($fxSib, 10, 1);
assert_true(!isset($fxSib->clients[10]) && isset($fxSib->clients[11]), 'sibling enabled relationship untouched');

foreach (['ru', 'en'] as $locale) {
    setPanelLang($locale);
    $msg = __('relationship.error.delete_enabled');
    assert_true($msg !== 'relationship.error.delete_enabled', "i18n {$locale} delete_enabled resolves");
    assert_true($msg !== '' && !str_contains($msg, '{'), "i18n {$locale} delete_enabled non-empty, no raw placeholders");
}

$index = (string) file_get_contents($testBase . '/web/index.php');
$editor = (string) file_get_contents($testBase . '/web/includes/relationship_editor.php');
assert_true(str_contains($index, 'clientRelationshipIsDeletable'), 'delete handler checks deletable helper');
assert_true(str_contains($index, 'relationship.error.delete_enabled'), 'delete handler uses delete_enabled flash');
assert_true(str_contains($index, 'Relationship delete refused (enabled)'), 'delete handler logs refusal');
assert_true(str_contains($editor, 'AND active = 0'), 'delete SQL requires inactive row');
assert_true(
    !str_contains($editor, 'mail_passage') && !str_contains((string) file_get_contents($testBase . '/web/index.php'), 'DELETE FROM mail'),
    'relationship delete does not touch journal tables (DAT-5 left to DB)'
);

echo $failures === 0
    ? "RESULT: ACT-8 delete guard OK\n"
    : "RESULT: {$failures} failure(s)\n";
exit($failures > 0 ? 1 : 0);