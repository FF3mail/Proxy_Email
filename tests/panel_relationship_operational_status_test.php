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

if ($failures > 0) {
    echo "\n{$failures} check(s) failed\n";
    exit(1);
}

echo "OK: panel relationship operational status checks passed\n";
exit(0);