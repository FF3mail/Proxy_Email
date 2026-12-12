#!/usr/bin/env php
<?php
/**
 * Issue #269 — panel must not show raw PDO/SQL text to operators (D-106, NFR-13).
 * Run: php tests/test_issue_269_panel_db_error_text.php
 */
declare(strict_types=1);

require_once __DIR__ . '/../web/includes/i18n.php';
initPanelI18n();
require_once __DIR__ . '/../web/includes/helpers.php';
require_once __DIR__ . '/../web/includes/maildir_resolver.php';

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

function makePdoException(string $message, string $sqlState, int $driverCode): PDOException
{
    $e = new PDOException($message, (int) $driverCode);
    $ref = new ReflectionObject($e);
    if ($ref->hasProperty('errorInfo')) {
        $prop = $ref->getProperty('errorInfo');
        $prop->setAccessible(true);
        $prop->setValue($e, [$sqlState, $driverCode, $message]);
    }

    return $e;
}

$rawSql = 'SQLSTATE[23000]: Integrity constraint violation: 1062 Duplicate entry '
    . "'dup@example.com' for key 'external_accounts.email_unique'";
$pdoDup = makePdoException($rawSql, '23000', 1062);
$pdoOther = makePdoException('SQLSTATE[23000]: Cannot delete or update a parent row', '23000', 1451);
$pdoGeneric = makePdoException('SQLSTATE[HY000]: General error: 2006 MySQL server has gone away', 'HY000', 2006);

$dupMsg = exceptionUserMessage($pdoDup);
assert_true(!str_contains($dupMsg, 'SQLSTATE'), 'exceptionUserMessage(duplicate PDO): no SQLSTATE in UI text');
assert_true(!str_contains($dupMsg, '1062'), 'exceptionUserMessage(duplicate PDO): no driver code in UI text');
assert_true(!str_contains($dupMsg, 'Duplicate entry'), 'exceptionUserMessage(duplicate PDO): no SQL fragment in UI text');
assert_true($dupMsg === __('error.database_general'), 'exceptionUserMessage(duplicate PDO): general localized message');

$genMsg = exceptionUserMessage($pdoGeneric);
assert_true(!str_contains($genMsg, 'SQLSTATE'), 'exceptionUserMessage(generic PDO): no SQLSTATE');
assert_true($genMsg === __('error.database_general'), 'exceptionUserMessage(generic PDO): general localized message');

$accountDupMsg = externalAccountSaveUserMessage($pdoDup);
assert_true(
    $accountDupMsg === __('account.error.duplicate_email'),
    'externalAccountSaveUserMessage: duplicate email specific message'
);
assert_true(!str_contains($accountDupMsg, 'SQLSTATE'), 'externalAccountSaveUserMessage(duplicate): no SQLSTATE');

$accountFkMsg = externalAccountSaveUserMessage($pdoOther);
assert_true(
    $accountFkMsg === __('error.database_general'),
    'externalAccountSaveUserMessage: other integrity → general message'
);

$localized = new LocalizedUserException('account.invalid_email');
assert_true(
    exceptionUserMessage($localized) === $localized->getUserMessage(),
    'LocalizedUserException unchanged via exceptionUserMessage'
);
assert_true(
    externalAccountSaveUserMessage($localized) === $localized->getUserMessage(),
    'LocalizedUserException unchanged via externalAccountSaveUserMessage'
);

assert_true(pdoDuplicateKeyViolation($pdoDup), 'pdoDuplicateKeyViolation detects 23000/1062');
assert_true(!pdoDuplicateKeyViolation($pdoOther), 'pdoDuplicateKeyViolation false for 1451');

$tmpLog = tempnam(sys_get_temp_dir(), 'issue269-walog-');
if ($tmpLog === false) {
    echo "FAIL: could not create temp log file\n";
    $failures++;
} else {
    @unlink($tmpLog);
    define('MAIL_PROXY_TEST_WEB_ADMIN_LOG', $tmpLog);
    $secretInMessage = 'connection failed password=super-secret-token value';
    $pdoWithSecret = makePdoException($secretInMessage, 'HY000', 1);
    writeLogThrowable('External account save error', $pdoWithSecret);

    $logBody = is_readable($tmpLog) ? (string) file_get_contents($tmpLog) : '';
    assert_true(str_contains($logBody, 'PDOException'), 'writeLogThrowable: class name in log');
    assert_true(str_contains($logBody, 'sqlstate=HY000'), 'writeLogThrowable: SQLSTATE in log');
    assert_true(str_contains($logBody, 'connection failed'), 'writeLogThrowable: exception message in log');
    assert_true(!str_contains($logBody, 'super-secret-token'), 'writeLogThrowable: secrets redacted in log');
    @unlink($tmpLog);
}

exit($failures === 0 ? 0 : 1);