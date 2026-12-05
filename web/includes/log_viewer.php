<?php
declare(strict_types=1);

require_once __DIR__ . '/log_tail.php';

const PANEL_LOG_DIR = '/var/log/mail-proxy';

/** @var array<string, string> */
const PANEL_ALLOWED_LOGS = [
    'daemon' => 'mail-proxy-daemon.log',
    'web' => 'web_admin.log',
];

const PANEL_LOG_LINES_MIN = 50;
const PANEL_LOG_LINES_MAX = 500;
const PANEL_LOG_LINES_DEFAULT = 200;

/**
 * Resolve allowlisted log file path. Returns null if invalid or traversal attempt.
 */
function resolvePanelLogPath(string $source): ?string
{
    if (!isset(PANEL_ALLOWED_LOGS[$source])) {
        return null;
    }

    $basename = PANEL_ALLOWED_LOGS[$source];
    $dir = realpath(PANEL_LOG_DIR);
    if ($dir === false) {
        return null;
    }

    $candidate = $dir . DIRECTORY_SEPARATOR . $basename;
    $resolved = realpath($candidate);

    // File may not exist yet; validate canonical path without requiring file
    if ($resolved !== false) {
        if (!str_starts_with($resolved, $dir . DIRECTORY_SEPARATOR) && $resolved !== $dir) {
            return null;
        }
        return $resolved;
    }

    // Construct expected path when file missing
    $expected = $dir . DIRECTORY_SEPARATOR . $basename;
    if (str_contains($basename, '..') || str_contains($basename, '/') || str_contains($basename, '\\')) {
        return null;
    }

    return $expected;
}

/**
 * Infer log level from message text (PHP web_admin.log lines have no explicit level).
 */
function detectPanelLogLevel(string $msg): string
{
    $upper = strtoupper($msg);
    if (str_contains($upper, 'ERROR') || str_contains($upper, 'CRITICAL')) {
        return 'ERROR';
    }
    if (str_contains($upper, 'WARN') || str_contains($upper, 'FAIL')) {
        return 'WARNING';
    }
    return 'INFO';
}

/**
 * Parse one daemon or web_admin.log line (monitor + dashboard).
 *
 * @return array{ts: string, level: string, message: string}|null
 */
function parseLogLine(string $line): ?array
{
    $line = trim($line);
    if ($line === '') {
        return null;
    }

    if (preg_match(
        '/^\[(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+00:00)\]\s+(.+)$/s',
        $line,
        $m
    )) {
        $msg = $m[2];
        return ['ts' => $m[1], 'level' => detectPanelLogLevel($msg), 'message' => $msg];
    }

    if (preg_match(
        '/^\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\]\s+(.+)$/s',
        $line,
        $m
    )) {
        $msg = $m[2];
        return ['ts' => $m[1], 'level' => detectPanelLogLevel($msg), 'message' => $msg];
    }

    if (preg_match(
        '/^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+00:00) \[([A-Z]+)\] \([^)]+\) (.+)$/s',
        $line,
        $m
    )) {
        return ['ts' => $m[1], 'level' => $m[2], 'message' => $m[3]];
    }

    if (preg_match(
        '/^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}) \[([A-Z]+)\] \([^)]+\) (.+)$/s',
        $line,
        $m
    )) {
        return ['ts' => $m[1], 'level' => $m[2], 'message' => $m[3]];
    }

    // Legacy mismatch (DEV-64): not produced by current mail-proxy-daemon.py
    if (preg_match(
        '/^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}),\d+\s+(DEBUG|INFO|WARNING|ERROR|CRITICAL)\s+\S+:\s+(.+)$/s',
        $line,
        $m
    )) {
        return ['ts' => $m[1], 'level' => strtoupper($m[2]), 'message' => $m[3]];
    }

    return null;
}

/**
 * Normalized UTC instant for sorting mixed legacy and ISO log timestamps.
 * Legacy "YYYY-MM-DD HH:MM:SS" without offset is treated as UTC (NFR-12 / DEV-58).
 */
function logTimestampSortKey(string $ts): int
{
    if (preg_match('/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+00:00$/', $ts)) {
        $dt = DateTimeImmutable::createFromFormat('Y-m-d\TH:i:sP', $ts);
        if ($dt !== false) {
            return $dt->getTimestamp();
        }
    }

    if (preg_match('/^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$/', $ts)) {
        $dt = DateTimeImmutable::createFromFormat(
            'Y-m-d H:i:s',
            $ts,
            new DateTimeZone('UTC')
        );
        if ($dt !== false) {
            return $dt->getTimestamp();
        }
    }

    return 0;
}

function normalizePanelLogLines(int $lines): int
{
    if ($lines < PANEL_LOG_LINES_MIN) {
        return PANEL_LOG_LINES_MIN;
    }
    if ($lines > PANEL_LOG_LINES_MAX) {
        return PANEL_LOG_LINES_MAX;
    }
    return $lines;
}

/**
 * Read last N lines from an allowlisted log (reuses monitor tail logic).
 *
 * @return array{path: string, lines: string[], readable: bool, error: string}
 */
function readPanelLogTail(string $source, int $lines): array
{
    $path = resolvePanelLogPath($source);
    if ($path === null) {
        return ['path' => '', 'lines' => [], 'readable' => false, 'error' => 'Недопустимый источник лога'];
    }

    if (!is_readable($path)) {
        return [
            'path' => $path,
            'lines' => [],
            'readable' => false,
            'error' => 'Файл лога недоступен для чтения',
        ];
    }

    $rawLines = tailFile($path, $lines);
    // Newest first for admin view
    return [
        'path' => $path,
        'lines' => array_reverse($rawLines),
        'readable' => true,
        'error' => '',
    ];
}
