#!/usr/bin/env php
<?php
/**
 * Issue #218 / DEV-58 — writeLog UTC timestamps and parseLogLine dual formats.
 * Run: php tests/test_issue_218_log_utc_timestamps.php
 */
declare(strict_types=1);

require_once __DIR__ . '/../web/includes/log_viewer.php';
require_once __DIR__ . '/../web/includes/helpers.php';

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

$isoTsPattern = '/^\[\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+00:00\] /';

// --- parseLogLine: new ISO and legacy forms ---
$webNew = '[2026-12-05T14:21:55+00:00] Panel login success for user=\'admin\'';
$webOld = '[2026-12-05 14:21:55] Panel login success';
$daemonNew = '2026-12-05T14:21:55+00:00 [ERROR] (MainThread) something broke';
$daemonOld = '2026-12-05 14:21:55 [WARNING] (Worker-1) legacy line';

$p1 = parseLogLine($webNew);
assert_true($p1 !== null && $p1['ts'] === '2026-12-05T14:21:55+00:00', 'parse web ISO');
$p2 = parseLogLine($webOld);
assert_true($p2 !== null && $p2['ts'] === '2026-12-05 14:21:55', 'parse web legacy');
$p3 = parseLogLine($daemonNew);
assert_true(
    $p3 !== null
    && $p3['level'] === 'ERROR'
    && $p3['ts'] === '2026-12-05T14:21:55+00:00',
    'parse daemon ISO'
);
$p4 = parseLogLine($daemonOld);
assert_true(
    $p4 !== null
    && $p4['level'] === 'WARNING'
    && $p4['ts'] === '2026-12-05 14:21:55',
    'parse daemon legacy space ts'
);

// --- writeLog under non-UTC timezone (skip if log dir not writable, as on some agents) ---
$logDir = '/var/log/mail-proxy';
$logWritable = is_dir($logDir) && is_writable($logDir);
if (!$logWritable) {
    $logWritable = @mkdir($logDir, 0750, true) && is_writable($logDir);
}
if (!$logWritable) {
    echo "SKIP: log dir not writable\n";
    exit($failures > 0 ? 1 : 0);
}

$priorTz = ini_get('date.timezone');
ini_set('date.timezone', 'Europe/Moscow');

$marker = 'ISSUE218-WRITETEST-' . bin2hex(random_bytes(4));
writeLog($marker);

$logPath = $logDir . '/web_admin.log';
$lastLine = '';
if (is_readable($logPath)) {
    $content = file($logPath, FILE_IGNORE_NEW_LINES);
    if (is_array($content)) {
        for ($i = count($content) - 1; $i >= 0; $i--) {
            if (str_contains((string) $content[$i], $marker)) {
                $lastLine = (string) $content[$i];
                break;
            }
        }
    }
}

assert_true($lastLine !== '', 'writeLog appended a line to web_admin.log');
assert_true((bool) preg_match($isoTsPattern, $lastLine), 'writeLog line has UTC ISO prefix');

ini_set('date.timezone', $priorTz !== false ? $priorTz : 'UTC');

exit($failures > 0 ? 1 : 0);