#!/usr/bin/env php
<?php
/**
 * Issue #221 / DEV-27 — buildWebAdminLogLine and writeLog actor/IP suffix (SEC-14).
 * Run: php tests/test_issue_221_writelog_actor.php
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

function assert_line_shape(string $line, string $msg): void
{
    assert_true(
        (bool) preg_match("/^" . preg_quote($msg, '/') . " user='[^']*' ip=[^\\s]+$/", $line),
        'line shape for: ' . $msg
    );
}

function assert_no_duplicate_actor_suffix(string $line): void
{
    assert_true(substr_count($line, " user='") === 1, 'exactly one user= suffix');
    assert_true(substr_count($line, ' ip=') === 1, 'exactly one ip= suffix');
}

// --- IP from getClientIp / REMOTE_ADDR ---
$priorServer = $_SERVER;
$_SERVER['REMOTE_ADDR'] = '203.0.113.50';
$lineIp = buildWebAdminLogLine('Referent updated: ID 12');
assert_true(str_ends_with($lineIp, " user='-' ip=203.0.113.50"), 'IP from REMOTE_ADDR when no session');
unset($_SERVER['REMOTE_ADDR']);
$lineNoIp = buildWebAdminLogLine('OAuth2 INIT ERROR: account 1 not found');
assert_true(str_ends_with($lineNoIp, " user='-' ip=-"), 'ip=- when REMOTE_ADDR missing');
$_SERVER = $priorServer;

// --- actorLogin overrides session ---
$_SESSION['admin_username_display'] = 'session_admin';
$lineActor = buildWebAdminLogLine('Panel login failed reason=throttled', 'attempted_user');
assert_true(str_ends_with($lineActor, " user='attempted_user' ip=-"), 'actorLogin wins over session');
$lineSession = buildWebAdminLogLine('Referent created: ID 3');
assert_true(str_ends_with($lineSession, " user='session_admin' ip=-"), 'session login when no actorLogin');
unset($_SESSION['admin_username_display']);

// --- sanitization ---
$_SERVER['REMOTE_ADDR'] = '10.0.0.1';
$dirty = "Line one\r\nLine two\ttab";
$sanitized = buildWebAdminLogLine($dirty);
assert_true(!str_contains($sanitized, "\n") && !str_contains($sanitized, "\r"), 'CR/LF folded to space in message');
assert_true(str_contains($sanitized, 'Line one Line two tab'), 'TAB becomes space');

$longLogin = str_repeat('a', 80);
$quoted = buildWebAdminLogLine('x', $longLogin);
assert_true(
    (bool) preg_match("/ user='a{64}' ip=/", $quoted),
    'login truncated to 64 chars'
);

$evil = "bob';DROP--";
$escaped = buildWebAdminLogLine('y', $evil);
assert_true(str_contains($escaped, "user='bob\\';DROP--'"), 'single quotes escaped in login');

$backslashLogin = "a\\b'c";
$escapedBs = buildWebAdminLogLine('z', $backslashLogin);
assert_true(str_contains($escapedBs, "user='a\\\\b\\'c'"), 'backslashes escaped before quotes in login');

$loginWithBreaks = "admin\r\ninjected\ttab";
$noBreakLine = buildWebAdminLogLine('evt', $loginWithBreaks);
assert_true(!preg_match('/[\r\n\t]/', $noBreakLine), 'login field strips TAB LF CR (no line breaks in line)');
assert_true(str_contains($noBreakLine, "user='admininjectedtab'"), 'login field merges after stripping breaks');

$invalidUtf8 = "ok_\xFF\xFE_tail";
$utf8Line = buildWebAdminLogLine($invalidUtf8, "usr_\x80\x81");
assert_true(str_contains($utf8Line, 'ok_') && str_contains($utf8Line, '_tail'), 'invalid UTF-8 in message not blanked');
assert_true(!str_ends_with(trim($utf8Line), "user=''"), 'invalid UTF-8 login not blanked to empty');

if (function_exists('mb_strcut')) {
    $wide = str_repeat("\xE4\xb8\xAD", 40);
    $wideLine = buildWebAdminLogLine('wide', $wide);
    assert_true(
        (bool) preg_match("/ user='(?:\xE4\xb8\xAD){21}' ip=/", $wideLine),
        'mb_strcut limits login to 64 bytes (21 CJK chars)'
    );
} else {
    echo "SKIP: mb_strcut unavailable\n";
}

// --- no duplicate embedded user=/ip= in typical caller message ---
$crud = buildWebAdminLogLine('Referent updated: ID 12');
assert_no_duplicate_actor_suffix($crud);
assert_line_shape($crud, 'Referent updated: ID 12');

// --- parseLogLine level inference with trailing admin login (ACC monitor) ---
$webWithSuffix = '[2026-12-05T14:22:10+00:00] Panel login success role=admin user=\'admin\' ip=203.0.113.9';
$parsed = parseLogLine($webWithSuffix);
assert_true(
    $parsed !== null
    && $parsed['level'] === 'INFO'
    && str_contains($parsed['message'], "user='admin'"),
    'parseLogLine INFO for login success with suffix admin (not confused by user=)'
);

$failLine = '[2026-12-05T14:22:11+00:00] Panel login failed user=\'nobody\' ip=203.0.113.9';
$parsedFail = parseLogLine($failLine);
assert_true(
    $parsedFail !== null && $parsedFail['level'] === 'WARNING',
    'parseLogLine WARNING still infers from failed in message body'
);

// --- writeLog integration ---
$logDir = '/var/log/mail-proxy';
$logWritable = is_dir($logDir) && is_writable($logDir);
if (!$logWritable) {
    $logWritable = @mkdir($logDir, 0750, true) && is_writable($logDir);
}
if (!$logWritable) {
    echo "SKIP: log dir not writable\n";
    exit($failures > 0 ? 1 : 0);
}

$_SERVER['REMOTE_ADDR'] = '192.0.2.44';
$marker = 'ISSUE221-WRITETEST-' . bin2hex(random_bytes(4));
writeLog($marker, 'actor_test');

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

$isoTsPattern = '/^\[\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+00:00\] /';
assert_true($lastLine !== '', 'writeLog appended integration line');
assert_true((bool) preg_match($isoTsPattern, $lastLine), 'writeLog keeps UTC ISO timestamp prefix (#223)');
assert_true(str_contains($lastLine, $marker), 'marker preserved in message');
assert_true(str_contains($lastLine, "user='actor_test'"), 'integration actorLogin suffix');
assert_true(str_contains($lastLine, 'ip=192.0.2.44'), 'integration IP suffix');
assert_no_duplicate_actor_suffix(substr($lastLine, (int) strpos($lastLine, '] ') + 2));

exit($failures > 0 ? 1 : 0);