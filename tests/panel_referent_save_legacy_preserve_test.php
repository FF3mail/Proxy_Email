#!/usr/bin/env php
<?php
/**
 * Issue #290 — referent save must not clear referents.local_inbox/local_outbox when
 * those fields are absent from the panel form.
 */
declare(strict_types=1);

$repoRoot = dirname(__DIR__);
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

final class ReferentSaveTestRedirect extends RuntimeException
{
}

$indexPath = $repoRoot . '/web/index.php';
$indexSource = file_get_contents($indexPath);
assert_true($indexSource !== false, 'read web/index.php');

if ($indexSource !== false) {
    assert_true(
        !str_contains($indexSource, "\$_POST['local_inbox']"),
        'save handler does not read POST local_inbox'
    );
    assert_true(
        !preg_match('/UPDATE referents[\s\S]*?local_inbox\s*=/', $indexSource),
        'UPDATE referents does not assign local_inbox'
    );
    assert_true(
        !preg_match('/INSERT INTO referents[\s\S]*?local_inbox/', $indexSource),
        'INSERT referents does not include local_inbox column'
    );
}

function panelReferentSaveLoadHandler(string $indexPath): void
{
    $src = file_get_contents($indexPath);
    if ($src === false) {
        throw new RuntimeException('index.php missing');
    }
    $start = strpos($src, 'function handleReferentSave(): void');
    $end = strpos($src, "\nfunction renderAccountForm(): void");
    if ($start === false || $end === false || $end <= $start) {
        throw new RuntimeException('handleReferentSave bounds not found in index.php');
    }
    eval(substr($src, $start, $end - $start));
}

$GLOBALS['test_pdo'] = new PDO('sqlite::memory:');
$GLOBALS['test_pdo']->setAttribute(PDO::ATTR_ERRMODE, PDO::ERRMODE_EXCEPTION);
// MariaDB NOW() used in handleReferentSave UPDATE.
$GLOBALS['test_pdo']->sqliteCreateFunction('NOW', static fn (): string => date('Y-m-d H:i:s'), 0);
$GLOBALS['test_flash'] = null;

function getPdo(): PDO
{
    return $GLOBALS['test_pdo'];
}

function writeLog(string $message, ?string $actorLogin = null): void
{
}

function __(string $key, array $params = []): string
{
    return $key;
}

function setFlash(string $type, string $message): void
{
    $GLOBALS['test_flash'] = ['type' => $type, 'message' => $message];
}

function redirectTo(string $action, array $params = []): void
{
    throw new ReferentSaveTestRedirect($action);
}

function redirectUsingReturnTo(
    string $defaultAction,
    array $defaultParams = [],
    int $referentIdFallback = 0
): void {
    throw new ReferentSaveTestRedirect($defaultAction);
}

function writeLogThrowable(string $context, Throwable $e): void
{
}

function exceptionUserMessage(Throwable $e): string
{
    return 'err';
}

/**
 * @return array{active: int, blocked: bool}
 */
function referentResolveActiveOnSave(object $pdo, int $referentId, int $requestedActive): array
{
    return ['active' => 0, 'blocked' => false];
}

$pdo = getPdo();
$pdo->exec(
    'CREATE TABLE referents (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        username TEXT NOT NULL,
        local_inbox TEXT NULL,
        local_outbox TEXT NULL,
        active INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NULL,
        updated_at TEXT NULL
    )'
);

panelReferentSaveLoadHandler($indexPath);

$pdo->prepare(
    'INSERT INTO referents (id, username, local_inbox, local_outbox, active)
     VALUES (1, ?, ?, ?, 0)'
)->execute([
    'Legacy Referent',
    'legacy-in@example.test',
    '/var/vmail/legacy/Maildir',
]);

$_SERVER['REQUEST_METHOD'] = 'POST';
$_POST = [
    'id' => '1',
    'username' => 'Legacy Referent Renamed',
    'csrf_token' => 't',
];
$_SESSION['csrf_token'] = 't';

try {
    handleReferentSave();
    assert_true(false, 'save should redirect, not return');
} catch (ReferentSaveTestRedirect) {
    echo "OK: handleReferentSave completed (redirect caught)\n";
}

$row = $pdo->query('SELECT username, local_inbox, local_outbox FROM referents WHERE id = 1')->fetch(PDO::FETCH_ASSOC);
assert_true(is_array($row), 'updated row exists');
if (is_array($row)) {
    assert_true($row['username'] === 'Legacy Referent Renamed', 'username updated from save');
    assert_true(
        $row['local_inbox'] === 'legacy-in@example.test',
        'local_inbox unchanged after save without form fields'
    );
    assert_true(
        $row['local_outbox'] === '/var/vmail/legacy/Maildir',
        'local_outbox unchanged after save without form fields'
    );
}

$_POST = [
    'id' => '0',
    'username' => 'Brand New Referent',
    'csrf_token' => 't',
];
try {
    handleReferentSave();
    assert_true(false, 'create save should redirect');
} catch (ReferentSaveTestRedirect) {
    echo "OK: handleReferentSave create completed (redirect caught)\n";
}

$newId = (int) $pdo->query('SELECT id FROM referents WHERE username = \'Brand New Referent\'')->fetchColumn();
$newRow = $pdo->prepare('SELECT local_inbox, local_outbox, active FROM referents WHERE id = ?');
$newRow->execute([$newId]);
$created = $newRow->fetch(PDO::FETCH_ASSOC);
assert_true(is_array($created) && $newId > 0, 'new referent inserted');
if (is_array($created)) {
    assert_true($created['local_inbox'] === null, 'new referent local_inbox NULL');
    assert_true($created['local_outbox'] === null, 'new referent local_outbox NULL');
    assert_true((int) $created['active'] === 0, 'new referent saved inactive (activation gate)');
}

echo $failures === 0 ? "RESULT: all OK\n" : "RESULT: {$failures} failure(s)\n";
exit($failures > 0 ? 1 : 0);