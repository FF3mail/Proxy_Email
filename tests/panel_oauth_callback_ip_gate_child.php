#!/usr/bin/env php
<?php
declare(strict_types=1);

// pragma: allowlist secret
/**
 * Subprocess worker: index.php IP gate for oauth_callback vs login (issue #202).
 * Usage: php tests/panel_oauth_callback_ip_gate_child.php <action> <remote_addr> [full_index]
 *   full_index — present truthy value to require web/index.php (public-IP cases only; no DB on 403).
 */

$action = $argv[1] ?? '';
$remoteAddr = $argv[2] ?? '';
$fullIndex = ($argv[3] ?? '') !== '';

$allowedActions = ['oauth_callback', 'login'];
if (!in_array($action, $allowedActions, true)) {
    fwrite(STDERR, "FAIL:bad_action\n");
    exit(1);
}
if ($remoteAddr === '' || filter_var($remoteAddr, FILTER_VALIDATE_IP) === false) {
    fwrite(STDERR, "FAIL:bad_ip\n");
    exit(1);
}

$repoBase = dirname(__DIR__);
$web = $repoBase . '/web';

function panelIpGateDeniedInBody(string $body): bool
{
    return str_contains($body, '403 Access Denied')
        || str_contains($body, '403 Доступ запрещён');
}

function panelIpGateEmitResult(string $body): int
{
    $ipDenied = http_response_code() === 403 && panelIpGateDeniedInBody($body);
    if ($ipDenied) {
        echo "RESULT:ip_denied\n";
        return 0;
    }

  foreach (headers_list() as $header) {
        if (stripos($header, 'Location:') !== false) {
            echo "RESULT:passed_ip_gate\n";
            return 0;
        }
    }

    if ($body !== '') {
        echo "RESULT:passed_ip_gate\n";
        return 0;
    }

    fwrite(STDERR, "FAIL:unexpected_empty_response\n");
    return 2;
}

if ($fullIndex) {
    chdir($web);
    $_GET = ['action' => $action];
    $_POST = [];
    $_SERVER['REQUEST_METHOD'] = 'GET';
    $_SERVER['REMOTE_ADDR'] = $remoteAddr;
    $_SERVER['SCRIPT_NAME'] = '/index.php';
    $_SERVER['PHP_SELF'] = '/index.php';

    $fullIndexOutcome = null;
    ob_start();
    register_shutdown_function(static function () use (&$fullIndexOutcome): void {
        $body = '';
        while (ob_get_level() > 0) {
            $body .= (string) ob_get_clean();
        }
        if ($fullIndexOutcome !== null) {
            return;
        }
        if (http_response_code() === 403 && panelIpGateDeniedInBody($body)) {
            $fullIndexOutcome = 'ip_denied';
            echo "RESULT:ip_denied\n";
            return;
        }
        foreach (headers_list() as $header) {
            if (stripos($header, 'Location:') !== false) {
                $fullIndexOutcome = 'passed_ip_gate';
                echo "RESULT:passed_ip_gate\n";
                return;
            }
        }
        if ($body !== '') {
            $fullIndexOutcome = 'passed_ip_gate';
            echo "RESULT:passed_ip_gate\n";
        }
    });

    try {
        require $web . '/index.php';
    } catch (Throwable $e) {
        fwrite(STDERR, 'FAIL:throw:' . $e->getMessage() . "\n");
        exit(3);
    }
    $body = (string) ob_get_clean();
    exit(panelIpGateEmitResult($body));
}

require_once $web . '/includes/helpers.php';
$_SERVER['REMOTE_ADDR'] = $remoteAddr;
ob_start();
checkLocalNetworkAccess();
$body = (string) ob_get_clean();
if ($body !== '') {
    fwrite(STDERR, "FAIL:helpers_gate_unexpected_body\n");
    exit(4);
}
echo "RESULT:passed_ip_gate\n";
exit(0);