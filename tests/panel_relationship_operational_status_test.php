#!/usr/bin/env php
<?php
/**
 * Issue #273 — ACT-12 relationship operational status (enabled / stopped / disabled).
 * Run: php tests/panel_relationship_operational_status_test.php
 */
declare(strict_types=1);

$testBase = dirname(__DIR__);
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

function assert_contains(string $haystack, string $needle, string $msg): void
{
    assert_true(str_contains($haystack, $needle), $msg);
}

require_once $testBase . '/web/includes/i18n.php';
require_once $testBase . '/web/includes/helpers.php';
initPanelI18n();
require_once $testBase . '/web/includes/relationship_editor.php';

$completeRow = [
    'id' => 1,
    'referent_id' => 10,
    'active' => 1,
    'referent_active' => 1,
    'external_client_email' => 'client@example.com',
    'local_client_email' => 'lc@example.test',
    'local_referent_email' => 'lr@example.test',
    'local_client_maildir' => '/var/vmail/vmail1/example.test/l/c/client/Maildir',
    'external_account_id' => 5,
    'ea_active' => 1,
    'ea_referent_id' => 10,
];

$stoppedRow = $completeRow;
$stoppedRow['referent_active'] = 0;

$disabledRow = $completeRow;
$disabledRow['active'] = 0;

$incompleteRow = $completeRow;
$incompleteRow['local_client_maildir'] = '';

if (!function_exists('relationshipOperationalStatus')) {
    assert_true(false, 'relationshipOperationalStatus() must exist for ACT-12');
} else {
    foreach (['ru', 'en'] as $lang) {
        setPanelLang($lang);

        $enabled = relationshipOperationalStatus($completeRow);
        assert_true($enabled['code'] === 'enabled', "{$lang}: client+referent on => enabled");
        assert_true(
            $enabled['label'] === __('relationship.operational.enabled'),
            "{$lang}: enabled label via i18n"
        );

        $stopped = relationshipOperationalStatus($stoppedRow);
        assert_true($stopped['code'] === 'stopped', "{$lang}: client on referent off => stopped");
        assert_true(
            $stopped['label'] === __('relationship.operational.stopped'),
            "{$lang}: stopped label via i18n"
        );

        $disabled = relationshipOperationalStatus($disabledRow);
        assert_true($disabled['code'] === 'disabled', "{$lang}: client off => disabled");
        assert_true(
            $disabled['label'] === __('relationship.operational.disabled'),
            "{$lang}: disabled label via i18n"
        );

        $incomplete = relationshipCompletenessLabel($incompleteRow);
        assert_true($incomplete['code'] === 'incomplete', "{$lang}: incomplete completeness code");

        $incompleteOperational = relationshipOperationalStatus($incompleteRow);
        ob_start();
        renderRelationshipStatusMarks($incompleteRow);
        $html = (string) ob_get_clean();
        assert_contains($html, h($incompleteOperational['label']), "{$lang}: render marks include operational label");
        assert_contains($html, 'data-rel-completeness="incomplete"', "{$lang}: render marks include completeness attr");
    }
}

$ru = file_get_contents($testBase . '/web/lang/ru.php');
$en = file_get_contents($testBase . '/web/lang/en.php');
assert_true($ru !== false && $en !== false, 'read lang files');
assert_contains($ru, "'relationship.operational.enabled' => 'Включена'", 'RU operational.enabled');
assert_contains($ru, "'relationship.operational.stopped' => 'Остановлена'", 'RU operational.stopped');
assert_contains($ru, "'relationship.operational.disabled' => 'Выключена'", 'RU operational.disabled');
assert_contains($en, "'relationship.operational.enabled' => 'Enabled'", 'EN operational.enabled');

$directory = file_get_contents($testBase . '/web/includes/directory_pages.php');
$card = file_get_contents($testBase . '/web/includes/referent_card_ui.php');
$helper = file_get_contents($testBase . '/web/includes/relationship_editor.php');
assert_true($directory !== false && $card !== false && $helper !== false, 'read UI sources');
assert_contains($directory, 'renderRelationshipStatusMarks($row)', 'directory clients list uses shared renderer');
assert_contains($directory, 'referent_active', 'directory clients query loads referent_active');
assert_contains($card, 'renderRelationshipStatusMarks($rel)', 'referent card relationship table uses shared renderer');
assert_contains($helper, 'renderRelationshipStatusMarks($row)', 'relationship list uses shared renderer');
assert_true(
    preg_match(
        '/function fetchRelationshipsForReferent\\(.*?referent_active/s',
        $helper
    ) === 1,
    'fetchRelationshipsForReferent loads referent_active'
);

// --- clients directory: real render over SQLite, so missing SELECT columns are caught ---
$db = new PDO('sqlite::memory:');
$db->setAttribute(PDO::ATTR_ERRMODE, PDO::ERRMODE_EXCEPTION);
$db->setAttribute(PDO::ATTR_DEFAULT_FETCH_MODE, PDO::FETCH_ASSOC);
$db->exec('CREATE TABLE referents (id INTEGER PRIMARY KEY, username TEXT, active INTEGER)');
$db->exec('CREATE TABLE external_accounts (id INTEGER PRIMARY KEY, referent_id INTEGER, email TEXT, active INTEGER)');
$db->exec('CREATE TABLE clients (id INTEGER PRIMARY KEY, referent_id INTEGER, active INTEGER, email TEXT,
    display_name TEXT, external_client_email TEXT, local_client_email TEXT, local_referent_email TEXT,
    local_client_maildir TEXT, external_account_id INTEGER)');
$db->exec("INSERT INTO referents VALUES (10, 'ref', 1)");
$db->exec("INSERT INTO external_accounts VALUES (5, 10, 'ea@example.com', 1)");
$db->exec("INSERT INTO clients VALUES (1, 10, 1, '', '', 'full@example.com', 'lc@example.test',
    'lr@example.test', '/var/vmail/a/Maildir', 5)");
$db->exec("INSERT INTO clients VALUES (2, 10, 1, '', '', 'part@example.com', 'lc2@example.test',
    'lr@example.test', '', 5)");

function renderHeader(string $title): void
{
}
function renderFooter(): void
{
}

require_once $testBase . '/web/includes/panel_modals.php';
require_once $testBase . '/web/includes/client_display.php';
require_once $testBase . '/web/includes/directory_pages.php';
setPanelLang('ru');
ob_start();
renderClientsDirectory($db);
$page = (string) ob_get_clean();

preg_match_all('/<tr tabindex="0".*?<\/tr>/s', $page, $m);
$byAddress = [];
foreach ($m[0] as $tr) {
    $byAddress[str_contains($tr, 'full@example.com') ? 'full' : 'part'] = $tr;
}
assert_true(count($byAddress) === 2, 'directory renders both relationships');
assert_true(
    isset($byAddress['full']) && !str_contains($byAddress['full'], 'data-rel-completeness'),
    'directory: complete relationship has no completeness mark'
);
assert_true(
    isset($byAddress['part']) && str_contains($byAddress['part'], 'data-rel-completeness="incomplete"'),
    'directory: incomplete relationship is marked'
);
assert_true(
    isset($byAddress['full']) && str_contains($byAddress['full'], __('relationship.operational.enabled')),
    'directory: complete relationship shows the ACT-12 status'
);

if ($failures > 0) {
    echo "\n{$failures} check(s) failed\n";
    exit(1);
}

echo "OK: panel relationship operational status checks passed\n";
exit(0);