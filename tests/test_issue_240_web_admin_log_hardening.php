#!/usr/bin/env php
<?php
/**
 * Issue #240 — web_admin.log hardening (SEC-9, SEC-14): stripAsciiControls, writeLog, referent save audit.
 * Run: php tests/test_issue_240_web_admin_log_hardening.php
 */
declare(strict_types=1);

ob_start();
require_once __DIR__ . '/../web/includes/log_viewer.php';
require_once __DIR__ . '/../web/includes/helpers.php';
ob_end_clean();

if (session_status() !== PHP_SESSION_ACTIVE) {
    session_start();
}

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

// --- (a) stripAsciiControlsForWebAdminLog ---
for ($byte = 0; $byte <= 0x1F; $byte++) {
    $ch = chr($byte);
    $out = stripAsciiControlsForWebAdminLog('before' . $ch . 'after');
    assert_true(
        !str_contains($out, $ch),
        sprintf('strips control byte 0x%02X', $byte)
    );
}
$del = "\x7F";
$outDel = stripAsciiControlsForWebAdminLog('x' . $del . 'y');
assert_true(!str_contains($outDel, $del), 'strips DEL 0x7F');

$printable = "Hello, World! 0123456789 @#\$%^&*()_+-=[]{}|;':\",./<>?";
assert_true(
    stripAsciiControlsForWebAdminLog($printable) === $printable,
    'keeps printable ASCII intact'
);

$cyrillic = 'Референт тест';
assert_true(
    stripAsciiControlsForWebAdminLog($cyrillic) === $cyrillic,
    'keeps valid UTF-8 Cyrillic'
);

$invalidUtf8 = "ok_\xFF\xFE_\n_tail";
$invalidOut = stripAsciiControlsForWebAdminLog($invalidUtf8);
assert_true(str_contains($invalidOut, 'ok_') && str_contains($invalidOut, '_tail'), 'invalid UTF-8 mix not blanked');
assert_true(str_contains($invalidOut, "\xFF") && str_contains($invalidOut, "\xFE"), 'invalid UTF-8 bytes preserved');
assert_true(!str_contains($invalidOut, "\n"), 'newline adjacent to invalid UTF-8 removed');
assert_true(!preg_match('/[\x00-\x1F\x7F]/', $invalidOut), 'no C0/DEL left in invalid UTF-8 mix');

$tabs = "a\tb\nc\rd";
$tabOut = stripAsciiControlsForWebAdminLog($tabs);
assert_true(!preg_match('/[\r\n\t]/', $tabOut), 'no TAB CR LF in result');
assert_true($tabOut === 'abcd', 'TAB CR LF removed leaving printable merge');

// --- (b) buildWebAdminLogLine / writeLog single physical line ---
$actorCrLf = "oper\r\nator";
$built = buildWebAdminLogLine('evt', $actorCrLf);
assert_true(!preg_match('/[\r\n]/', $built), 'buildWebAdminLogLine: no CR/LF in full line with dirty actor');

$tmpLog = tempnam(sys_get_temp_dir(), 'issue240-walog-');
if ($tmpLog === false) {
    echo "FAIL: could not create temp log file\n";
    $failures++;
} else {
    @unlink($tmpLog);
    define('MAIL_PROXY_TEST_WEB_ADMIN_LOG', $tmpLog);
    $_SERVER['REMOTE_ADDR'] = '198.51.100.7';
    $marker = 'ISSUE240-SINGLELINE-' . bin2hex(random_bytes(4));
    writeLog($marker, "login\r\nbreak");

    $lines = [];
    if (is_readable($tmpLog)) {
        $lines = file($tmpLog, FILE_IGNORE_NEW_LINES | FILE_SKIP_EMPTY_LINES) ?: [];
    }
    assert_true(count($lines) === 1, 'writeLog via test seam yields exactly one line in temp file');
    if (count($lines) === 1) {
        assert_true(str_contains($lines[0], $marker), 'marker in integration line');
        assert_true(!preg_match('/[\r\n]/', $lines[0]), 'integration line has no embedded CR/LF');
        assert_true(str_contains($lines[0], "user='loginbreak'"), 'actor CRLF stripped in written line');
    }
    @unlink($tmpLog);
}

// --- (c) structural test: handleReferentSave early failures call writeLog ---
$indexSource = file_get_contents(__DIR__ . '/../web/index.php');
if ($indexSource === false) {
    echo "FAIL: could not read web/index.php\n";
    $failures++;
} else {
    $checks = [
        'normalization' => [
            'writeLog',
            'Referent save rejected: local inbox normalization failed',
            'setFlash(\'error\', $e->getUserMessage())',
        ],
        'mailbox verify' => [
            'writeLog',
            'Referent save rejected: local mailbox verification failed',
            'setFlash(\'error\', $msg)',
        ],
        'outbox resolve' => [
            'writeLog',
            'Referent save rejected: outbox maildir resolution failed',
            'setFlash(\'error\', $e->getUserMessage())',
        ],
    ];
    foreach ($checks as $name => $needles) {
        $wpos = strpos($indexSource, $needles[1]);
        assert_true($wpos !== false, "structural: message present for {$name}");
        if ($wpos === false) {
            continue;
        }
        $before = substr($indexSource, max(0, $wpos - 400), 400);
        assert_true(
            str_contains($before, 'writeLog('),
            "structural: writeLog precedes flash for {$name} (within branch)"
        );
        $after = substr($indexSource, $wpos, 600);
        assert_true(
            strpos($after, $needles[2]) !== false,
            "structural: setFlash still follows writeLog for {$name}"
        );
    }
    echo "NOTE: referent-save writeLog checks are structural (source parse), not behavioural.\n";
}

exit($failures > 0 ? 1 : 0);