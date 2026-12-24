# 4. Конфигурация системы

## 4.1. Обзор конфигурационных файлов

| Файл | Владелец | Права | Содержимое |
|------|----------|-------|------------|
| `/etc/mail-proxy/crypto.key` | root:mail-proxy-crypto | 0640 | 32 байта hex — ключ AES-256-GCM |
| `/etc/mail-proxy/db.conf` | root:mail-proxy-crypto | 0640 | Секция `[db]`: host, user, pass, name |
| `/var/www/mail-proxy/config.php` | root:root | 0644 | `APP_BASE_URL` для OAuth |
| `/etc/systemd/system/mail-proxy.service` | root:root | 0644 | Unit systemd с hardening |
| `/etc/nginx/sites-available/mail-proxy.conf` | root:root | 0644 | Виртуальный хост панели |

> **Никогда не копируйте `crypto.key` между серверами без плана миграции** — зашифрованные пароли на другом сервере станут нечитаемыми.

---

## 4.2. Файл db.conf

Пример (пароль задаётся инсталлятором):

```ini
[db]
db_host = 127.0.0.1
db_user = mail_proxy
db_pass = сгенерированный_пароль
db_name = mail_proxy
```

**Комментарий:** пароль **без** кавычек. Инсталлятор специально избегает кавычек, чтобы Python `configparser` и PHP `parseIniSection()` читали файл одинаково, в том числе при спецсимволах `#`, `=` в пароле.

Проверка чтения:

```bash
python3 -c "import configparser; c=configparser.ConfigParser(); c.read('/etc/mail-proxy/db.conf'); print(c['db']['db_user'])"
```

---

## 4.3. Переменные окружения демона

Задаются в `mail-proxy.service` или через `systemctl edit mail-proxy`:

| Переменная | По умолчанию | Назначение |
|------------|--------------|------------|
| `MAX_INBOUND_MESSAGE_BYTES` | 209715200 (200 MiB) | Макс. размер входящего письма с IMAP |
| `LARGE_MESSAGE_THRESHOLD_BYTES` | 20971520 (20 MiB) | Размер «большого» письма для ограничения параллельной обработки (NFR-2): строго больше порога. Минимально допустимое значение — 1048576 байт (1 MiB); при значении ниже минимума, отрицательном или нечисловом демон пишет предупреждение в журнал и использует значение по умолчанию (20 MiB) |
| `LARGE_MESSAGE_MAX_CONCURRENT` | 2 | Одновременно обрабатываемых больших писем (входящих и исходящих суммарно) |

Пример override:

```bash
systemctl edit mail-proxy
```

```ini
[Service]
Environment=MAX_INBOUND_MESSAGE_BYTES=104857600
```

Затем `systemctl daemon-reload && systemctl restart mail-proxy`.

---

## 4.4. Схема базы данных

База `mail_proxy`, таблицы:

### referents — референты

| Поле | Описание |
|------|----------|
| `username` | Имя для отображения в панели |
| `local_inbox` | **Legacy (nullable):** не владеет маршрутизацией связей |
| `local_outbox` | **Legacy (nullable):** не используется для исходящего watch |
| `active` | Родительский административный выключатель (kill-switch) |

> **Владение ящиками — на уровне связи.** Каждая связь Референт ↔ Клиент имеет свои
> независимые внешний клиент, внешний референт, локальный клиент и локальный референт.
> Исходящий watch смотрит на `clients.local_client_maildir`, не на `referents.local_outbox`.

### clients — связи с клиентами (ClientRelationship)

| Поле | Описание |
|------|----------|
| `external_client_email` | Внешний ящик клиента (этой связи) |
| `local_client_email` | Локальный ящик клиента |
| `local_referent_email` | Локальный ящик референта (этой связи) |
| `external_account_id` | Внешний ящик референта (1:1 со связью) |
| `local_client_maildir` | Путь Maildir для исходящего watchdog |

### external_accounts — внешние ящики

| Поле | Описание |
|------|----------|
| `email` | Адрес внешнего ящика |
| `username` | Логин IMAP/SMTP (если отличается от email) |
| `password_enc` | Зашифрованный пароль (plain auth) |
| `auth_type` | `plain` или `oauth2` |
| `imap_host`, `imap_port`, `imap_encryption` | Параметры IMAP |
| `smtp_host`, `smtp_port`, `smtp_encryption` | Параметры SMTP |
| `client_id`, `client_secret_enc` | Для OAuth2 |

Демон использует **`username` + `password_enc`**, не устаревшие имена колонок `imap_user` / `imap_pass_enc`.

### oauth_tokens

Один токен на аккаунт (`UNIQUE(account_id)`). Демон обновляет access token по refresh token.

### oauth_providers

Предзаполнены: Google, Yandex, Microsoft. Можно редактировать endpoints в панели (с проверкой SSRF).

### panel_admins — операторы панели

| Поле | Описание |
|------|----------|
| `username` | Логин оператора |
| `password_hash` | `password_hash()` PHP (не Cryptor) |
| `role` | `master` (один, seed установщиком) или `admin` |
| `active` | `0` — вход запрещён |

---

## 4.5. Согласованные лимиты (150 МБ вложение)

Значения из `configure_limits.sh`:

| Компонент | Параметр | Значение | Назначение |
|-----------|----------|----------|------------|
| Postfix | `message_size_limit` | 209715200 (~200 МБ) | Максимальный размер письма |
| Postfix | `mailbox_size_limit` | 314572800 (~300 МБ) | Максимальный размер ящика |
| Nginx | `client_max_body_size` | 2M | Лимит тела HTTP-запроса веб-панели |
| PHP | `upload_max_filesize` | 2M | Лимит загружаемого файла |
| PHP | `post_max_size` | 2M | Лимит тела POST-запроса панели |
| PHP | `memory_limit` | 256M | Лимит памяти PHP-процесса |
| MariaDB | `max_allowed_packet` | 256M | Макс. размер пакета для крупных данных |

После изменения лимитов перезапустите затронутые сервисы (скрипт делает это автоматически).

> **Интерактивные запросы** при запуске `configure_limits.sh` (квоты `vmail.mailbox`) — см. [03-installation.md](03-installation.md) §3.5.

---

## 4.6. Константы демона (обычно не меняют)

| Константа | Значение | Комментарий |
|-----------|----------|-------------|
| `IMAP_POLL_INTERVAL` | 60 с | Интервал опроса внешнего IMAP |
| `IMAP_WORKER_COUNT` | 20 | Параллельные IMAP-задачи |
| `SMTP_WORKER_COUNT` | 20 | Параллельные SMTP-отправки |
| `IMAP_QUEUE_MAXSIZE` | 5000 | Размер очереди в памяти |
| `SMTP_QUEUE_MAXSIZE` | 1000 | |
| `DB_POOL_SIZE` | 12 | Пул соединений MySQL |
| `TEMP_DIR` | `/var/spool/mail-proxy/tmp` | Временные файлы писем |
| `REQUIRE_TLS` | True | STARTTLS обязателен для `smtp_encryption=tls` |

Изменение воркеров требует правки `mail-proxy-daemon.py` и оценки RAM — не делайте без нагрузочного теста.

---

## 4.7. Валидация настроек аккаунта (FIX P7)

Перед каждым IMAP/SMTP-соединением демон проверяет:

- `auth_type` ∈ `plain`, `oauth2`
- `imap_encryption` / `smtp_encryption` ∈ `none`, `ssl`, `tls`

Недопустимое значение в БД → запись в лог, аккаунт **пропускается** (без подстановки «умолчаний»). Это защита от SQL-инъекций и порчи данных.

Проверка в логе:

```bash
grep -E "Invalid (auth_type|imap_encryption|smtp_encryption)" /var/log/mail-proxy/mail-proxy-daemon.log
```

---

## 4.8. Защита от oversized IMAP (P4)

До загрузки RFC822 демон запрашивает `RFC822.SIZE`. Если размер неизвестен или превышает лимит — письмо не загружается. После 3 пропусков подряд UID помечается `\Seen`, чтобы не зациклиться.

Логи:

```bash
grep -E "IMAP size skip|size probe failed|size skip limit reached" /var/log/mail-proxy/mail-proxy-daemon.log | tail -20
```

---

## 4.9. Nginx и передача IP клиента

Для корректной работы `checkLocalNetworkAccess()` Nginx должен передавать реальный IP через FastCGI:

```nginx
fastcgi_param HTTP_X_REAL_IP $remote_addr;
fastcgi_param HTTP_X_FORWARDED_FOR $proxy_add_x_forwarded_for;
```

**Не используйте** `$http_x_real_ip` — клиент сможет подменить IP.

Подробнее — [08-security.md](08-security.md).

---

## 4.10. Ручное создание референта в БД (не рекомендуется)

Предпочтительно — через панель. При экстренном SQL убедитесь, что:

1. У референта есть имя и при необходимости `active` (родительский выключатель)
2. Каждая связь в `clients` имеет свои четыре адреса + `external_account_id` + `local_client_maildir`
3. `referents.local_inbox` / `local_outbox` можно оставить NULL — они не владеют маршрутизацией
4. Пароли шифруются тем же `crypto.key` (через PHP `Cryptor`)

---

*Предыдущий: [03-installation.md](03-installation.md) · Следующий: [05-web-panel.md](05-web-panel.md)*


---

## 4.11. Inbound attachment policy

Код: `attachment_policy.py`, точка входа демона — `classify_inbound_attachments`.

| Константа | Значение |
|-----------|----------|
| `APPROVED_ARCHIVE_EXTENSIONS` | Архивы (входящие и исходящие) |
| `IMAGE_EXTENSIONS` | Изображения (входящие и исходящие) |
| `APPROVED_INBOUND_EXTENSIONS` | Архивы ∪ изображения (без SVG); полный список для входящих и исходящих |
| `MAX_INBOUND_ATTACHMENTS` | 20 |
| `DETAIL_MAX_LEN` | 1024 (усечение `detail` в журнале) |

Порядок проверок: N=0 → `zero_attachments`; N>20 → `too_many_attachments`;
`check_inbound_subject` (D7); фильтр расширений; fan-out индексов
`deliver_indexes` через `rebuild_inbound_fanout` (без собственной
фильтрации расширений). Дочерний Subject = sanitized filename (D8).

`DISPOSAL_MISSING_FILENAME` / inline policy: см. журнал решений проекта. Shared
enumerator: rebuild imports `enumerate_attachable_parts` from this module.

---

## 4.12. Шаблоны тем входящих писем без вложений

Страницы «Шаблоны тем» в панели нет, пункта меню тоже нет. Таблица `subject_templates` есть. Набор шаблонов меняют напрямую в базе `mail_proxy`.

### Назначение

Входящее письмо известного отправителя работающей связи, в котором нет ни одной части-вложения, демон сверяет с шаблонами. Если начало темы совпадает с шаблоном, письмо пропускается референту как подтверждение получения: без вложений, с полной темой исходного письма (управляющие символы из темы убираются), текстовая часть пустая. Уведомление референту не отправляется.

Начальный набор, который создают `schema.sql` и миграция `011`:

| Шаблон |
|--------|
| `Re:` |
| `RE:` |
| `Re_` |
| `Re :` |
| `RE :` |

Ключ таблицы — колонка `template VARCHAR(255)` с collation `utf8mb4_bin`, первичный ключ по `template`. Регистр в ключе различается: `Re:` и `RE:` — разные строки.

### Правило сравнения

1. Правило применяется только к **входящему** письму без вложений. Исходящее письмо без вложений по шаблону не пропускается: оно утилизируется с причиной `zero_attachments`.
2. Тема берётся после разворачивания строк заголовка и раскодирования RFC 2047. Пробелы по краям не отбрасываются, регистр не меняется, нормализации Unicode нет.
3. Совпадение — точный префикс: первые символы темы должны совпасть с шаблоном. `Re: файл` подходит под `Re:`; `re: файл` под `Re:` не подходит; `XRe: файл` не подходит.
4. Демон читает таблицу запросом `SELECT template FROM subject_templates ORDER BY template` и берёт первый подошедший шаблон в этом порядке.
5. Пустой шаблон в таблице нельзя оставлять: пустая строка является префиксом любой темы.

Письмо **с** вложением этим правилом не обрабатывается. Для входящего архива тема по-прежнему должна совпадать с именем файла. Входящее письмо без вложений, тема которого не начинается ни с одного шаблона, обрабатывается как раньше: утилизация с причиной `zero_attachments`.

### Что пишет журнал

При успешной доставке в `mail_passage_journal` пишется `event_type=delivered`, направление `inbound`, причина `subject_template`, признак уведомления `0`. Вкладка «Прохождение писем» показывает такую строку как обычное доставленное входящее письмо; отдельной русской подписи для `subject_template` в языковом файле панели нет. Несовпавшее письмо без вложений попадает во вкладку «Нестандартные события» как `disposed` / `zero_attachments`.

### Как смотреть, добавить и удалить шаблон

Перед изменением сохраните резервную копию базы. Установщик резервную копию БД и конфигурации не делает.

Подключение — через `/etc/mail-proxy/db.conf`, без пароля в argv:

```bash
umask 077
APP_CNF="$(mktemp)"
chmod 600 "$APP_CNF"
python3 - /etc/mail-proxy/db.conf "$APP_CNF" <<'PY'
import configparser
import sys

def cv(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'

cfg = configparser.ConfigParser()
cfg.read(sys.argv[1])
with open(sys.argv[2], "w", encoding="utf-8") as f:
    f.write("[client]\n")
    f.write(f"user={cv(cfg.get('db', 'db_user'))}\n")
    f.write(f"password={cv(cfg.get('db', 'db_pass'))}\n")
PY
mysql --defaults-file="$APP_CNF" --default-character-set=utf8mb4 mail_proxy -e "SELECT template FROM subject_templates ORDER BY template;"
mysql --defaults-file="$APP_CNF" --default-character-set=utf8mb4 mail_proxy -e "INSERT INTO subject_templates (template) VALUES ('Ответ:');"
mysql --defaults-file="$APP_CNF" --default-character-set=utf8mb4 mail_proxy -e "DELETE FROM subject_templates WHERE template = 'Ответ:';"
rm -f "$APP_CNF"
```

Параметр `--default-character-set=utf8mb4` задаёт кодировку клиента mysql явно. Пишите шаблон точно, с нужным регистром и пробелами: ключ `utf8mb4_bin` это учитывает. `WHERE template = 'ответ:'` не удалит строку `Ответ:`.

Перезапуск демона после изменения таблицы не нужен. Демон кэширует список шаблонов на 30 секунд и затем читает таблицу снова. Срок кэша 30 секунд и отсутствие необходимости перезапуска взяты из кода (`subject_templates.py`).

Повторный запуск установщика снова применяет миграцию `011`: таблица создаётся, если её нет; collation ключа выставляется в `utf8mb4_bin`; пять начальных шаблонов снова вставляются. Если начальный шаблон удалили вручную, повторная установка вернёт его.
