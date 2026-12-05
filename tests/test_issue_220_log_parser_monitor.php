#!/usr/bin/env php
<?php
/**
 * Issue #220 / DEV-64 — shared log parser for monitor + dashboard (OPS-4, ACC-107).
 * Run: php tests/test_issue_220_log_parser_monitor.php
 */
declare(strict_types=1);

require_once __DIR__ . '/../web/includes/log_viewer.php';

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

/** @param list<array{ts: string, level: string, message: string}> $events */
function sortEventsNewestFirst(array $events): array
{
    usort(
        $events,
        static fn(array $a, array $b): int => logTimestampSortKey($b['ts']) <=> logTimestampSortKey($a['ts'])
    );
    return $events;
}

$daemonIso = '2026-12-05T14:21:55+00:00 [ERROR] (MainThread) SMTP handshake failed';
$daemonLegacy = '2026-12-05 14:21:55 [WARNING] (Worker-1) MariaDB unavailable during ping';
$webIso = '[2026-12-05T14:22:10+00:00] Panel ERROR: login rejected for user=\'admin\'';
$webLegacy = '[2026-12-05 14:22:10] Panel WARNING: stale session';
$commaLegacy = '2026-12-05 14:21:55,123 ERROR mail_proxy.daemon: legacy rotating handler line';

$pDaemonIso = parseLogLine($daemonIso);
assert_true(
    $pDaemonIso !== null
    && $pDaemonIso['ts'] === '2026-12-05T14:21:55+00:00'
    && $pDaemonIso['level'] === 'ERROR'
    && $pDaemonIso['message'] === 'SMTP handshake failed',
    'daemon ISO level and message'
);

$pDaemonLegacy = parseLogLine($daemonLegacy);
assert_true(
    $pDaemonLegacy !== null
    && $pDaemonLegacy['level'] === 'WARNING'
    && str_contains($pDaemonLegacy['message'], 'MariaDB unavailable'),
    'daemon legacy space timestamp'
);

$pWebIso = parseLogLine($webIso);
assert_true(
    $pWebIso !== null
    && $pWebIso['level'] === 'ERROR'
    && str_contains($pWebIso['message'], 'login rejected'),
    'web_admin ISO infers ERROR from message'
);

$pWebLegacy = parseLogLine($webLegacy);
assert_true(
    $pWebLegacy !== null
    && $pWebLegacy['level'] === 'WARNING',
    'web_admin legacy infers WARNING'
);

$pComma = parseLogLine($commaLegacy);
assert_true(
    $pComma !== null
    && $pComma['level'] === 'ERROR',
    'comma-millis legacy branch kept'
);

assert_true(parseLogLine('') === null, 'empty line dropped');
assert_true(parseLogLine('   ') === null, 'whitespace-only dropped');
assert_true(
    parseLogLine('Traceback (most recent call last):') === null,
    'traceback continuation dropped'
);
assert_true(
    parseLogLine('  File "/opt/mail-proxy/mail-proxy-daemon.py", line 99, in main') === null,
    'stack frame continuation dropped'
);

// Mixed legacy + ISO same calendar day: lexicographic strcmp on ts misorders by real time.
$olderLegacyLine = '2026-12-05 14:21:00 [WARNING] (MainThread) legacy line at :00';
$newerIsoLine = '2026-12-05T14:21:59+00:00 [ERROR] (MainThread) ISO line at :59';
$older = parseLogLine($olderLegacyLine);
$newer = parseLogLine($newerIsoLine);
assert_true($older !== null && $newer !== null, 'mixed-format lines parse');

if ($older !== null && $newer !== null) {
    $strcmpWrong = strcmp($older['ts'], $newer['ts']) < 0;
    assert_true(
        $strcmpWrong,
        'strcmp puts legacy space line before ISO at same day (illustrates bug)'
    );

    $sorted = sortEventsNewestFirst([$older, $newer]);
    assert_true(
        $sorted[0]['level'] === 'ERROR'
        && $sorted[0]['ts'] === '2026-12-05T14:21:59+00:00'
        && $sorted[1]['ts'] === '2026-12-05 14:21:00',
        'mixed same-day order newest-first: ISO :59 then legacy :00'
    );
}

assert_true(
    logTimestampSortKey('2026-12-05T14:21:59+00:00') > logTimestampSortKey('2026-12-05 14:21:00'),
    'sort keys reflect real UTC ordering across formats'
);

exit($failures > 0 ? 1 : 0);