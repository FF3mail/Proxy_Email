"""Scenario catalogue and expected daemon behaviour at RC 9a2c94d."""

from __future__ import annotations

from dataclasses import dataclass
from typing import List, Literal

SHA = '9a2c94dd35b92e1f12bff561c481b3fbc7867c9c'
BASE = f'https://github.com/FF3mail/Proxy_Email/blob/{SHA}'


def _u(path: str, line: int) -> str:
    return f'{BASE}/{path}#L{line}'


@dataclass(frozen=True)
class Scenario:
    id: str
    title_ru: str
    tab: Literal['client', 'referent']
    send_description_ru: str
    expected_ru: str
    sources: List[str]


SCENARIOS: List[Scenario] = [
    Scenario(
        id='inbound_normal',
        title_ru='Входящее: одно вложение, тема = имя файла',
        tab='client',
        send_description_ru='Письмо с вложением a.zip, тема a.zip, на внешний ящик референта.',
        expected_ru=(
            'Демон доставляет референту одно локальное письмо на каждое вложение: '
            'Subject = a.zip, From/To по связи (INB-3, REB-1). Исходное письмо удаляется '
            'из внешнего ящика. Журнал: delivered. См. ACC-41.'
        ),
        sources=[
            _u('docs/SPEC.md', 110),
            _u('docs/SPEC.md', 807),
            _u('mail-proxy-daemon.py', 1762),
            _u('message_rebuild.py', 90),
        ],
    ),
    Scenario(
        id='inbound_multi',
        title_ru='Входящее: несколько вложений (картинки)',
        tab='client',
        send_description_ru='Три вложения p.jpg, q.png, p.jpg (разное содержимое).',
        expected_ru=(
            'Три отдельных письма референту, темы по именам файлов; дубликаты имён не '
            'объединяются (REB-1, REB-2). Тема исходного письма для чистых изображений '
            'не проверяется (REB-3). См. ACC-42.'
        ),
        sources=[
            _u('docs/SPEC.md', 813),
            _u('docs/SPEC.md', 178),
            _u('attachment_policy.py', 645),
        ],
    ),
    Scenario(
        id='inbound_wrong_subject',
        title_ru='Входящее: неверная тема (архив)',
        tab='client',
        send_description_ru='Вложение a.zip, тема «Отчёт».',
        expected_ru=(
            'SPEC/ACC-45: не доставляется, складируется (INB-10), журнал subject_mismatch, '
            'уведомление референту. Код RC: journal_disposed + удаление из IMAP без '
            'хранилища и без уведомления (DEV-17, DEV-22).'
        ),
        sources=[
            _u('docs/SPEC.md', 831),
            _u('mail-proxy-daemon.py', 1888),
            _u('docs/SPEC.md', 1466),
            _u('docs/SPEC.md', 1471),
        ],
    ),
    Scenario(
        id='inbound_disallowed_ext',
        title_ru='Входящее: запрещённое расширение',
        tab='client',
        send_description_ru='Вложение x.exe.',
        expected_ru=(
            'Ни одного доставленного письма. SPEC: INB-10, причина disallowed_extension. '
            'Код: disposed в журнале, IMAP delete; хранилища нет (DEV-22).'
        ),
        sources=[_u('docs/SPEC.md', 845), _u('attachment_policy.py', 49), _u('docs/SPEC.md', 1471)],
    ),
    Scenario(
        id='inbound_no_attachments',
        title_ru='Входящее: без вложений',
        tab='client',
        send_description_ru='Только текст, тема «Тест» (не шаблон).',
        expected_ru=(
            'Нет доставки. Если тема совпадает с шаблоном из subject_templates — passthrough '
            '(REB-6, PR #293). Иначе INB-10 zero_attachments: код удаляет из ящика с журналом, '
            'без уведомления (DEV-17); хранилища нет (DEV-22). ACC-47.'
        ),
        sources=[
            _u('docs/SPEC.md', 848),
            _u('mail-proxy-daemon.py', 1819),
            _u('docs/SPEC.md', 1522),
        ],
    ),
    Scenario(
        id='inbound_too_many',
        title_ru='Входящее: больше 20 вложений',
        tab='client',
        send_description_ru='21 вложение-изображение .png.',
        expected_ru=(
            'Доставки нет; причина too_many_attachments (REB-3, MAX=20 в '
            'attachment_policy.py). INB-10 / disposed, IMAP delete (DEV-22). ACC-47.'
        ),
        sources=[_u('attachment_policy.py', 44), _u('docs/SPEC.md', 848)],
    ),
    Scenario(
        id='inbound_nameless',
        title_ru='Входящее: вложение без имени файла',
        tab='client',
        send_description_ru='Одно вложение без filename в Content-Disposition.',
        expected_ru=(
            'Доставки нет; missing_filename (ACC-48). Код: journal_disposed, удаление из '
            'IMAP; хранилище не используется (DEV-22).'
        ),
        sources=[_u('docs/SPEC.md', 854), _u('attachment_policy.py', 52)],
    ),
    Scenario(
        id='inbound_oversize',
        title_ru='Входящее: превышение лимита размера',
        tab='client',
        send_description_ru=(
            'Письмо с вложением a.zip. Поле «Размер письма» задаёт размер всего письма '
            'на проводе (несжимаемые stored-данные ZIP), по умолчанию 2 МиБ = 2097152 байт. '
            'Администратор сначала снижает MAX_INBOUND_MESSAGE_BYTES до 1048576 systemd drop-in, '
            'как в ACC-50:\n'
            'mkdir -p /etc/systemd/system/mail-proxy.service.d\n'
            "printf '%s\\n' '[Service]' 'Environment=MAX_INBOUND_MESSAGE_BYTES=1048576' "
            '> /etc/systemd/system/mail-proxy.service.d/mail-tester-size.conf\n'
            'systemctl daemon-reload\n'
            'systemctl restart mail-proxy\n'
            'Затем отправить письмо и ждать 3 цикла опроса IMAP '
            '(IMAP_POLL_INTERVAL=60 с, около 3 минут). После проверки снять только этот drop-in, '
            'не трогая routing.conf:\n'
            'rm -f /etc/systemd/system/mail-proxy.service.d/mail-tester-size.conf\n'
            'systemctl daemon-reload\n'
            'systemctl restart mail-proxy\n'
            'Если лимит вернуть слишком рано (до трёх циклов пропуска), после перезапуска '
            'письмо ~2 МиБ окажется меньше восстановленного лимита 200 МиБ и будет обработано '
            'как обычное входящее: доставлено референту. Сценарий ACC-50 не выполнится. '
            'Перезапуск службы также обнуляет счётчик пропусков.'
        ),
        expected_ru=(
            'Пока размер > MAX_INBOUND_MESSAGE_BYTES: пропуск без удаления (до 3 циклов). '
            'После MAX_SIZE_SKIP_RETRIES=3 — только \\Seen, письмо остаётся (DEV-22). '
            'Запись size_limit в журнал по INB-6 отсутствует (DEV-5). ACC-50.'
        ),
        sources=[
            _u('mail-proxy-daemon.py', 243),
            _u('mail-proxy-daemon.py', 1346),
            _u('docs/SPEC.md', 1454),
            _u('docs/SPEC.md', 866),
        ],
    ),
    Scenario(
        id='inbound_nested',
        title_ru='Входящее: вложенное письмо (message/rfc822)',
        tab='client',
        send_description_ru='Вложение message/rfc822 + a.zip.',
        expected_ru=(
            'Доставляется одно локальное письмо с вложением a.zip (Subject = a.zip). '
            'Вложение message/rfc822 с disposition attachment не извлекается: journal skipped, '
            'причина nested_message. Исходное письмо остаётся во внешнем ящике с \\Seen, '
            'не удаляется (partial_inbound_extraction). SPEC INB-11: складировать исходник — '
            'в коде хранилища нет (DEV-22). См. ACC-49; ACC-48 шаг 2 — только nested, без доставки.'
        ),
        sources=[
            _u('docs/SPEC.md', 859),
            _u('attachment_policy.py', 562),
            _u('mail-proxy-daemon.py', 1927),
            _u('relationship_routing.py', 321),
        ],
    ),
    Scenario(
        id='inbound_unknown_sender_hint',
        title_ru='Входящее: неизвестный отправитель (подсказка)',
        tab='client',
        send_description_ru=(
            'Укажите в поле From адрес, не привязанный ни к одной связи на этом внешнем '
            'аккаунте (SMTP должен разрешить такой From).'
        ),
        expected_ru=(
            'Локальной доставки нет, уведомления референту нет (INB-4). Исходное письмо '
            'удаляется из внешнего ящика; журнал disposed, причина no_relationship (ACC-43).'
        ),
        sources=[_u('docs/SPEC.md', 819), _u('mail-proxy-daemon.py', 1715)],
    ),
    Scenario(
        id='outbound_normal',
        title_ru='Исходящее: нормальное письмо',
        tab='referent',
        send_description_ru='С локального референта на локального клиента: a.zip, тема a.zip.',
        expected_ru=(
            'Клиенту на внешний ящик: одно вложение, Subject = a.zip, текст REB-5 (REB-4). '
            'Файл убирается из Maildir/new, журнал delivered. OUT-3. ACC-52. Пара From/To: '
            'DEV-1 (проверка To contains local_client).'
        ),
        sources=[_u('docs/SPEC.md', 883), _u('message_rebuild.py', 31), _u('docs/SPEC.md', 1450)],
    ),
    Scenario(
        id='outbound_wrong_subject',
        title_ru='Исходящее: «неверная» тема',
        tab='referent',
        send_description_ru='Вложение Photo.JPG, тема «Отчёт».',
        expected_ru=(
            'Доставка успешна: Subject исходящего = Photo.JPG, тема исходного не проверяется '
            '(REB-3, D-100). ACC-53.'
        ),
        sources=[
            _u('docs/SPEC.md', 890),
            _u('attachment_policy.py', 458),
            _u('message_rebuild.py', 401),
        ],
    ),
    Scenario(
        id='outbound_template_subject',
        title_ru='Исходящее: тема шаблона (Re: …) без вложений',
        tab='referent',
        send_description_ru='Без вложений, тема начинается с «Re: » (шаблон по умолчанию в поле).',
        expected_ru=(
            'SPEC/ACC-64: passthrough клиенту с темой Re:… (REB-6). Код RC: zero_attachments → '
            'validate_single_archive → journal_disposed + уведомление, файл удаляется; '
            'очереди отложенных нет (DEV-73, DEV-8, DEV-9).'
        ),
        sources=[
            _u('docs/SPEC.md', 964),
            _u('docs/SPEC.md', 1522),
            _u('mail-proxy-daemon.py', 2481),
        ],
    ),
]


def scenario_by_id(scenario_id: str) -> Scenario:
    for s in SCENARIOS:
        if s.id == scenario_id:
            return s
    raise KeyError(scenario_id)


def scenarios_for_tab(tab: str) -> List[Scenario]:
    return [s for s in SCENARIOS if s.tab == tab]