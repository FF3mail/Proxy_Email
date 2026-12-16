#!/usr/bin/env php
<?php
/**
 * SEC-5 / ACC-93 — external account login and password stored as entered (no trim).
 * Run: php tests/panel_external_account_sec5_notrim_test.php
 */
declare(strict_types=1);

define('MAILBOX_VERIFY_ALLOW_HOOKS', true);

$testBase = dirname(__DIR__);
require_once $testBase . '/web/includes/i18n.php';
initPanelI18n();
require_once $testBase . '/web/includes/mailbox_verify.php';
require_once $testBase . '/web/includes/Cryptor.php';
require_once $testBase . '/web/includes/referent_card_ui.php';

$failures = 0;
$checks = 0;

function assert_true(bool $cond, string $msg): void
{
    global $failures, $checks;
    $checks++;
    if (!$cond) {
        echo "FAIL: {$msg}\n";
        $failures++;
    } else {
        echo "OK: {$msg}\n";
    }
}

function extract_imap_plain_auth(string $written): ?string
{
    if (preg_match('/AUTHENTICATE PLAIN ([A-Za-z0-9+\/=]+)/', $written, $m) !== 1) {
        return null;
    }
    $decoded = base64_decode($m[1], true);
    return is_string($decoded) ? $decoded : null;
}

/** Same entry point as handleAccountSave(); falls back to legacy trim before SEC-5 fix. */
function sec5_parse_post(array $post): array
{
    if (function_exists('mailboxVerifyExternalAccountLoginPasswordFromPost')) {
        return mailboxVerifyExternalAccountLoginPasswordFromPost($post);
    }

    return [
        'username' => trim((string) ($post['username'] ?? '')),
        'password' => trim((string) ($post['password'] ?? '')),
    ];
}

function temp_cryptor(): MailProxy\Cryptor
{
    $hex = str_repeat('ab', 32);
    $path = sys_get_temp_dir() . '/mail-proxy-sec5-test-' . getmypid() . '.key';
    file_put_contents($path, $hex . "\n");
    return new class ($path) extends MailProxy\Cryptor {
        public function __construct(private string $testKeyPath)
        {
            $rawKey = file_get_contents($this->testKeyPath);
            if ($rawKey === false || trim($rawKey) === '') {
                throw new RuntimeException('test key missing');
            }
            $trimmed = trim($rawKey);
            $keyProp = (new ReflectionClass(MailProxy\Cryptor::class))->getProperty('key');
            $keyProp->setAccessible(true);
            $keyProp->setValue($this, hash('sha256', $trimmed, true));
        }
    };
}

$loginSpaced = ' L user ';
$passSpaced = " p\x20ass ";
$loginSpacesOnly = '   ';
$loginSpacesTrimWouldCollapse = '  x  ';

// (a) Parse + encrypt round-trip matches lengths (SEC-5 storage path).
$post = ['username' => $loginSpaced, 'password' => $passSpaced];
$parsed = sec5_parse_post($post);
assert_true(
    $parsed['username'] === $loginSpaced && strlen($parsed['username']) === strlen($loginSpaced),
    'a) login stored length matches input (len=' . strlen($loginSpaced) . ')'
);
assert_true(
    $parsed['password'] === $passSpaced && strlen($parsed['password']) === strlen($passSpaced),
    'a) password stored length matches input (len=' . strlen($passSpaced) . ')'
);
$cryptor = temp_cryptor();
$enc = $cryptor->encrypt($parsed['password']);
$dec = $cryptor->decrypt($enc);
assert_true(hash_equals($passSpaced, $dec), 'a) password decrypt equals input by hash_equals');

// (e) spaces-only login is not treated as empty string.
$postSpacesLogin = ['username' => $loginSpacesOnly, 'password' => 'plain-secret'];
$parsedSpaces = sec5_parse_post($postSpacesLogin);
assert_true($parsedSpaces['username'] !== '', 'e) spaces-only login is not empty string');
assert_true(
    strlen($parsedSpaces['username']) === strlen($loginSpacesOnly),
    'e) spaces-only login length preserved (len=' . strlen($loginSpacesOnly) . ')'
);

$autocompleteSpaced = referentCardExternalUsernameAutocompleteValue($loginSpacesTrimWouldCollapse);
assert_true(
    $autocompleteSpaced === $loginSpacesTrimWouldCollapse,
    'autocomplete username preserved without trim (len=' . strlen($loginSpacesTrimWouldCollapse) . ')'
);
assert_true(
    referentCardExternalUsernameAutocompleteValue('') === null,
    'autocomplete skips empty username'
);

// (b) Connection check receives login/password unchanged (IMAP AUTH PLAIN payload).
mailboxVerifyResetHooks();
$streams = [];
mailboxVerifySetHooks(
    static function (string $host, int $port, string $encryption, float $timeout, ?string $connectIp) use (&$streams) {
        $imap = [
            '* OK [CAPABILITY IMAP4rev1 AUTH=PLAIN SASL-IR] ready',
            'a001 OK authenticated',
        ];
        $smtp = [
            '220 smtp ready',
            '250-mail.test hello',
            '250-STARTTLS',
            '250 AUTH PLAIN',
            '220 go ahead',
            '250-mail.test hello',
            '250 AUTH PLAIN',
            '235 2.7.0 accepted',
        ];
        $script = str_contains(strtolower($host), 'imap') ? $imap : $smtp;
        $stream = new MailboxVerifyStream($script);
        $streams[] = $stream;
        return $stream;
    },
    null,
    null,
    static fn(string $host): array => ['198.51.100.10']
);
$sess = [];
$ok = verifyExternalReferentMailbox([
    'email' => 'ref@example.test',
    'username' => $loginSpaced,
    'auth_mode' => 'plain',
    'secret' => $passSpaced,
    'imap_host' => 'imap.example.test',
    'imap_port' => 993,
    'imap_encryption' => 'ssl',
    'smtp_host' => 'smtp.example.test',
    'smtp_port' => 587,
    'smtp_encryption' => 'tls',
], $sess);
$imapWritten = '';
foreach ($streams as $idx => $stream) {
    if ($idx === 0) {
        $imapWritten = implode('', $stream->written());
    }
}
$plainPayload = extract_imap_plain_auth($imapWritten);
$expectedInner = "\x00{$loginSpaced}\x00{$passSpaced}";
assert_true(!empty($ok['ok']), 'b) probe ok with spaced credentials');
assert_true(
    $plainPayload === $expectedInner,
    'b) IMAP AUTH PLAIN uses login/password unchanged (inner len=' . strlen((string) $plainPayload) . ')'
);

// (c) Edit with empty password keeps stored password (save plan).
$existing = [
    'email' => 'ref@example.test',
    'username' => 'user@example.test',
    'auth_type' => 'plain',
    'password_enc' => 'enc',
    'imap_host' => 'imap.example.test',
    'imap_port' => 993,
    'imap_encryption' => 'ssl',
    'smtp_host' => 'smtp.example.test',
    'smtp_port' => 587,
    'smtp_encryption' => 'tls',
];
$incoming = $existing;
$incoming['password'] = '';
$plan = mailboxVerifyPlanAccountSave($incoming, $existing);
assert_true(($plan['action'] ?? '') === 'skip', 'c) empty password on unchanged edit skips probe');
assert_true(empty($plan['use_stored_password']), 'c) no stored password fetch when identity unchanged');

$incoming['username'] = 'user2@example.test';
$plan2 = mailboxVerifyPlanAccountSave($incoming, $existing);
assert_true(
    ($plan2['action'] ?? '') === 'probe' && !empty($plan2['use_stored_password']),
    'c) username change with empty password uses stored password'
);

$incoming2 = $existing;
$incoming2['username'] = 'user2@example.test';
$incoming2['password'] = 'new-secret';
$plan3 = mailboxVerifyPlanAccountSave($incoming2, $existing);
assert_true(($plan3['action'] ?? '') === 'probe' && empty($plan3['use_stored_password']), 'c) new password triggers probe with typed secret');

// (d) Normal credentials still work.
$postNormal = ['username' => 'plain@example.test', 'password' => 'secret'];
$parsedNormal = sec5_parse_post($postNormal);
$planCreate = mailboxVerifyPlanAccountSave([
    'email' => 'plain@example.test',
    'username' => $parsedNormal['username'],
    'auth_type' => 'plain',
    'password' => $parsedNormal['password'],
    'imap_host' => 'imap.example.test',
    'imap_port' => 993,
    'imap_encryption' => 'ssl',
    'smtp_host' => 'smtp.example.test',
    'smtp_port' => 587,
    'smtp_encryption' => 'tls',
], null);
assert_true(($planCreate['action'] ?? '') === 'probe', 'd) normal create still probes');

echo "\nRan {$checks} checks.\n";
exit($failures > 0 ? 1 : 0);