<?php
declare(strict_types=1);

/**
 * Issue #271 — local_client_maildir must be re-resolved when local_client_email changes (VAL-3, VAL-6).
 */

require_once __DIR__ . '/../web/includes/i18n.php';
initPanelI18n();
require_once __DIR__ . '/../web/includes/relationship_editor.php';

$failures = 0;

function assert_true(bool $cond, string $msg): void
{
    global $failures;
    if (!$cond) {
        echo "FAIL: {$msg}\n";
        $failures++;
    }
}

function assert_throws_referent_maildir(callable $fn, string $msg): void
{
    try {
        $fn();
        assert_true(false, $msg . ' (expected ReferentMaildirException)');
    } catch (ReferentMaildirException $e) {
        assert_true($e->getTranslationKey() === 'referent.mailbox_not_found', $msg . ' exception key');
    }
}

$vmail = [
    'client@local.test' => '/var/vmail/vmail1/local.test/c/l/i/client/Maildir',
    'other@local.test' => '/var/vmail/vmail1/local.test/o/t/h/other/Maildir',
    'brandnew@local.test' => '/var/vmail/vmail1/local.test/b/r/a/brandnew/Maildir',
];

$lookup = static function (string $email) use ($vmail): string {
    if (!isset($vmail[$email])) {
        throw new ReferentMaildirException('referent.mailbox_not_found', ['email' => $email]);
    }

    return $vmail[$email];
};

$existing = [
    'local_client_email' => 'client@local.test',
    'local_client_maildir' => '/var/vmail/vmail1/local.test/c/l/i/client/Maildir',
];

$resolved = resolveRelationshipClientMaildirForSave(
    '/var/vmail/vmail1/local.test/c/l/i/client/Maildir',
    'other@local.test',
    $existing,
    $lookup
);
assert_true(
    $resolved === '/var/vmail/vmail1/local.test/o/t/h/other/Maildir',
    'email changed: ignore posted old path, resolve from new mailbox'
);

assert_throws_referent_maildir(
    static fn () => resolveRelationshipClientMaildirForSave(
        '/var/vmail/vmail1/local.test/c/l/i/client/Maildir',
        'missing@local.test',
        $existing,
        $lookup
    ),
    'email changed to nonexistent mailbox blocks resolve'
);

$unchanged = resolveRelationshipClientMaildirForSave('', 'client@local.test', $existing, $lookup);
assert_true(
    $unchanged === '/var/vmail/vmail1/local.test/c/l/i/client/Maildir',
    'email unchanged: reuse stored maildir when form posts empty maildir'
);

$postedWhileUnchanged = resolveRelationshipClientMaildirForSave(
    '/var/vmail/posted/Maildir',
    'client@local.test',
    $existing,
    $lookup
);
assert_true(
    $postedWhileUnchanged === '/var/vmail/posted/Maildir',
    'email unchanged: posted maildir still accepted'
);

$newRel = resolveRelationshipClientMaildirForSave('', 'brandnew@local.test', null, $lookup);
assert_true(
    $newRel === '/var/vmail/vmail1/local.test/b/r/a/brandnew/Maildir',
    'new relationship: resolve from mailbox when maildir not posted'
);

$newRelPosted = resolveRelationshipClientMaildirForSave(
    '/var/vmail/manual/Maildir',
    'brandnew@local.test',
    null,
    $lookup
);
assert_true(
    $newRelPosted === '/var/vmail/manual/Maildir',
    'new relationship: posted maildir preserved'
);

$collision = evaluateRelationshipMaildirPathCollision(
    1,
    101,
    '/var/vmail/vmail1/local.test/o/t/h/other/Maildir',
    [
        ['id' => 102, 'referent_id' => 1, 'local_client_maildir' => '/var/vmail/vmail1/local.test/o/t/h/other/Maildir'],
    ],
    []
);
assert_true($collision !== null, 'collision check runs on newly resolved path after email change');

if ($failures > 0) {
    echo "RESULT: {$failures} failure(s)\n";
    exit(1);
}
echo "OK: issue #271 maildir on email change checks passed\n";
