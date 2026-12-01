#!/usr/bin/env php
<?php
declare(strict_types=1);

// pragma: allowlist secret
/**
 * Issue #202 — oauth_callback must pass the same IP allow-list as other index.php actions.
 */

$failures = 0;
$repoBase = dirname(__DIR__);
$child = $repoBase . '/tests/panel_oauth_callback_ip_gate_child.php';
$php = PHP_BINARY;
$indexPath = $repoBase . '/web/index.php';

function assert_true(bool $cond, string $msg): void
{
    global $failures;
    if (!$cond) {
        echo "FAIL: {$msg}\n";
        $failures++;
        return;
    }
    echo "OK: {$msg}\n";
}

function runIpGateChild(string $php, string $child, string $action, string $ip, bool $fullIndex): array
{
    $cmd = [$php, $child, $action, $ip];
    if ($fullIndex) {
        $cmd[] = '1';
    }
    $proc = proc_open(
        $cmd,
        [1 => ['pipe', 'w'], 2 => ['pipe', 'w']],
        $pipes,
        $repoBase = dirname(__DIR__)
    );
    if (!is_resource($proc)) {
        return ['code' => 1, 'stdout' => '', 'stderr' => 'proc_open_failed'];
    }
    $stdout = (string) stream_get_contents($pipes[1]);
    $stderr = (string) stream_get_contents($pipes[2]);
    fclose($pipes[1]);
    fclose($pipes[2]);
    $code = proc_close($proc);

    return ['code' => $code, 'stdout' => trim($stdout), 'stderr' => $stderr];
}

$indexSrc = (string) file_get_contents($indexPath);
assert_true(
    !str_contains($indexSrc, "if (\$action !== 'oauth_callback')"),
    'index.php: no oauth_callback IP exemption'
);
$gatePos = strpos($indexSrc, 'checkLocalNetworkAccess();');
$sessionPos = strpos($indexSrc, 'startPanelSession();');
assert_true(
    $gatePos !== false && $sessionPos !== false && $gatePos < $sessionPos,
    'index.php: checkLocalNetworkAccess() before startPanelSession()'
);

$publicCases = [
    ['oauth_callback', '203.0.113.50'],
    ['login', '203.0.113.50'],
];
foreach ($publicCases as [$action, $ip]) {
    $run = runIpGateChild($php, $child, $action, $ip, true);
    assert_true($run['code'] === 0, "{$action} public {$ip}: child exit 0");
    assert_true(
        $run['stdout'] === 'RESULT:ip_denied',
        "{$action} public {$ip}: IP allow-list 403"
    );
}

$allowedIps = [
    ['oauth_callback', '10.20.30.40'],
    ['oauth_callback', '172.16.5.6'],
    ['oauth_callback', '192.168.1.100'],
    ['oauth_callback', '127.0.0.1'],
    ['oauth_callback', '::1'],
];
foreach ($allowedIps as [$action, $ip]) {
    $run = runIpGateChild($php, $child, $action, $ip, false);
    assert_true($run['code'] === 0, "{$action} {$ip}: helpers gate child exit 0");
    assert_true(
        $run['stdout'] === 'RESULT:passed_ip_gate',
        "{$action} {$ip}: private/loopback not IP-rejected"
    );
}

// Old exemption semantics: public oauth_callback would not invoke checkLocalNetworkAccess().
require_once $repoBase . '/web/includes/helpers.php';
$_SERVER['REMOTE_ADDR'] = '203.0.113.99';
$action = 'oauth_callback';
ob_start();
if ($action !== 'oauth_callback') {
    checkLocalNetworkAccess();
}
$oldBody = (string) ob_get_clean();
assert_true(
    $oldBody === '' && http_response_code() !== 403,
    'regression replica: old exemption skips IP deny for public oauth_callback'
);

exit($failures > 0 ? 1 : 0);