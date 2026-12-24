# 3. Установка DELTA-transit

## 3.1. Способ установки

| Способ | Скрипт | Когда использовать |
|--------|--------|-------------------|
| **Установка** | `delta-transit-install.sh` | Новый сервер или первое развёртывание |

Далее описан путь через `delta-transit-install.sh`.

---

## 3.2. Подготовка

### Шаг 1. Получите архив поставки на сервер (INS-16, INS-17)

1. Скопируйте на сервер **файл архива** и **файл контрольной суммы SHA-256** (обязательная часть поставки).
2. Проверьте сумму **до** распаковки:

```bash
sha256sum -c delta-transit-<version>.tar.gz.sha256
```

При несовпадении суммы архив **не используйте**.

3. Распакуйте архив в рабочий каталог, где должны оказаться `delta-transit-install.sh`, `mail-proxy-daemon.py`, `schema.sql`, каталог `web/`:

```bash
mkdir -p /[REDACTED]/delta-transit-install
tar -xzf delta-transit-<version>.tar.gz -C /[REDACTED]/delta-transit-install
cd /[REDACTED]/delta-transit-install
```

> **Комментарий:** клон репозитория git на сервере **не требуется** и не является способом поставки для эксплуатации. Установщик берёт файлы из **текущего каталога** распакованного архива.

### Шаг 2. Убедитесь, что базовая почта работает

```bash
# Пример: отправка тестового письма локальному пользователю
echo "test" | mail -s "preflight" user@yourdomain.local
```

Проверьте появление письма в Maildir или через IMAP-клиент.

### Шаг 3. (Опционально) Переменные окружения

```bash
# Больше воркеров PHP-FPM на мощном сервере
export PHP_FPM_MAX_CHILDREN=20

# Зеркало pip при медленном PyPI
export PARAM_PIP_MIRROR="https://pypi.org/simple/"
```

---

## 3.3. Запуск инсталлятора

```bash
chmod +x delta-transit-install.sh configure_limits.sh
./delta-transit-install.sh
```

Скрипт запросит:

1. **Public URL** — HTTPS-адрес панели (не `https://mail-proxy.local`)
2. **Пароль root MariaDB** — установщик сначала проверяет `mysql -u root -e "SELECT 1"` (`mysql_root_can_use_socket`). Если команда **успешна**, пароль **не запрашивается**, `MYSQL_ROOT_PASSWORD` остаётся пустым, а операции root в фазе Database идут через `mysql -u root` по сокету (без `-p` и без файла параметров). Если проверка **неуспешна** (в том числе при ошибке **1698** «Access denied» у root с плагином `unix_socket`, когда клиент без пароля не проходит), выводится скрытый запрос `MariaDB root password:`, введённое значение проверяется через `mysql_root_client` (`SELECT 1`); при неверном пароле установка **прерывается** с `MariaDB root password validation failed` — «угадать» пароль через обход на сокет в этом пути нельзя, потому что сокет уже признан недоступным. Все вызовы с непустым паролем используют временный файл параметров клиента (`chmod 600`, `mysql --defaults-file=…`), **без** `-p` в argv. Пароли с символами `$`, кавычками и обратным слэшем поддерживаются (значения `user` и `password` в файле записываются в двойных кавычках через Python). Временные cnf удаляются после вызова и при прерывании установки (SIGINT/SIGTERM).
3. **Зеркало pip** — Enter для стандартного PyPI
4. **Учётная запись master панели** — если в БД ещё нет активного `panel_admins` с `role='master'`:
   - `Panel master username:` — имя оператора (до 100 символов)
   - `Panel master password:` / `Confirm panel master password:` — скрытый ввод, минимум 8 символов

> **Комментарий:** скрипт интерактивный. Без интерактивного TTY и без уже существующего активного master установщик **прервётся в Preflight** с инструкцией по ручному seed (см. [05-web-panel.md](05-web-panel.md) §5.2). Для автоматизации URL изучите `ask_public_url` — при необходимости можно заранее экспортировать `PARAM_APP_URL`.

---

## 3.4. Фазы установки

Инсталлятор выполняет фазы по порядку:

| Фаза | Что делает |
|------|------------|
| Preflight | Проверка файлов, запрос URL и паролей |
| Packages | apt-пакеты, пользователь `vmail`, каталоги |
| Database | Создание БД, импорт `schema.sql` (только пустая БД), idempotent-миграции `panel_admins` и `panel_login_attempts` (`migrations/007_panel_login_attempts.sql` от root), `db.conf` |
| UsersGroups | Группы `mail-proxy-crypto`, `mail-proxy-logs`, права на `/var/vmail` |
| Python | venv, `pip install -r requirements.txt`, копирование демона |
| Web | rsync `web/` → `/var/www/mail-proxy`, `APP_BASE_URL` в config.php |
| Postfix | Базовые настройки для локальной доставки |
| Dovecot | Проверка/настройка Maildir |
| PHP | Лимиты upload, FPM pool; для панели нужен модуль **php-intl** (устанавливается вместе с `php-cli` / `php-fpm`) |
| Nginx | Виртуальный хост; интерактивный выбор TLS: self-signed (по умолчанию), существующие файлы сертификата или certbot/Let's Encrypt (если hostname панели резолвится в публичный IPv4) |
| Systemd | `mail-proxy.service`, logrotate |
| Validation | Проверка сервисов и логов |
| Audit | Права crypto.key, изоляция www-data от Maildir |

В конце выводится отчёт и пути к файлам:

```
/root/delta-transit-install-report.txt
/etc/mail-proxy/install-secrets.txt
```

**Сохраните `install-secrets.txt` в защищённое хранилище** и удалите с сервера после переноса паролей, если политика безопасности это требует.

---

## 3.5. Настройка лимитов (отдельный шаг)

Если лимиты не были применены внутри инсталлятора или вы обновляете существующий хост:

```bash
./configure_limits.sh
```

Скрипт настраивает Postfix, Dovecot, MariaDB, Nginx и PHP-FPM для вложений **до 150 МБ** (SMTP ~200 МБ). Перед изменением создаёт резервные копии конфигов с суффиксом `.bak_YYYYMMDD_…`.

Postfix и Dovecot перезапускаются **только если оба** прошли проверку конфигурации — это защита от ситуации «один сервис сломан, второй перезапущен».

### Dovecot (LIM-3): эффективные значения

Помимо правки файлов в `/etc/dovecot`, скрипт **проверяет эффективные** значения через `doveconf` и целится в параметры LIM-3:

| Параметр | Протокол / область | Значение |
|----------|-------------------|----------|
| `quota_full_tempfail` | `lmtp`, `lda` | `yes` |
| `mail_max_userip_connections` | `imap`, `pop3` | `50` |
| `imap_max_line_length` | `imap` | `262144` (в выводе doveconf может быть `256 k`) |

При необходимости изменения выполняются **пробный прогон** на временной копии дерева конфигурации Dovecot; в продакшен-файлы пишется только после успешной проверки. Разнесённая схема с `conf.d` распознаётся по строкам `!include conf.d/*.conf` или абсолютным `!include` / `!include_try` для `/etc/dovecot/conf.d/*.conf`. На монолитном iRedMail (`dovecot.conf` без такого include) `quota_full_tempfail=yes` задаётся **на верхнем уровне** `dovecot.conf` (эффективно для `lmtp` и `lda`). Перед записью по-прежнему создаётся один бэкап на файл за запуск (суффикс `.bak_…`; файлы `*.bak_*` не трогаются). Если после записи `doveconf` показывает несовпадение или `doveconf` недоступен, Dovecot помечается как ошибка и **не перезапускается** (вместе с Postfix). Синтаксис конфигурации по-прежнему проверяется `dovecot -n` (сообщения stderr выводятся при ошибке).

Повторный запуск при уже действующих лимитах **идемпотентен**: лишних бэкапов и записей не создаёт.

### Интерактивные запросы (обязательны)

После настройки `max_allowed_packet` в MariaDB скрипт **останавливается и ждёт ввода с клавиатуры**. Без ответов он не продолжит настройку Nginx/PHP-FPM и перезапуск служб.

**Запрос 1 — пароль root MariaDB**

```
MySQL root password:
```

- Ввод **скрыт** (символы не отображаются).
- Используется тот же пароль `root`, что при первоначальной установке MariaDB / iRedMail.
- Нужен для `UPDATE vmail.mailbox SET quota = …` от имени root: при непустом пароле клиент вызывается через временный файл параметров (`chmod 600`, `mysql --defaults-file=…`), **без** `-p` в argv; при пустом пароле — `mysql -u root` по сокету.

**Запрос 2 — выбор почтовых ящиков**

```
Email-адреса через запятую или --all-referents:
```

Допустимы **два варианта**:

1. **Список через запятую** — например `referent1@example.com, referent2@example.com`. Скрипт выполняет  
   `UPDATE vmail.mailbox SET quota = 10240 WHERE username IN ('…');`
2. **Флаг `--all-referents`** — дополнительный запрос `Домен:` и SQL  
   `UPDATE vmail.mailbox SET quota = 10240 WHERE username LIKE '%@<домен>';`  
   (квота для всех ящиков домена).

В колонке `vmail.mailbox.quota` (iRedMail) значение хранится в **мегабайтах**; `10240` = **10 ГБ** дисковой квоты на ящик (отдельно от лимитов Postfix/Nginx на размер вложения).

После запроса выводится `Updated mailbox rows: N`. При `N = 0` проверьте адреса или домен.

> **Не для автоматизации:** у `configure_limits.sh` **нет флагов** для пароля или списка ящиков. Перенаправление stdin (`echo … | ./configure_limits.sh`) и запуск из cron/CI **не поддерживаются** — оператор должен отвечать на запросы вручную в интерактивной SSH-сессии.

## 3.5.1. HSTS на vhost панели (SEC-12, INS-15)

По умолчанию заголовок **HSTS** (`Strict-Transport-Security`) **не добавляется**. В интерактивной установке после выбора источника TLS-сертификата установщик спрашивает, включать ли HSTS на vhost панели; ответ по умолчанию — **нет** (Enter = нет). Браузеры кэшируют HSTS до года (`max-age=31536000`).

Выбор оператора сохраняется в `/etc/mail-proxy/panel-hsts` (одна строка: `enabled` или `disabled`, владелец `root:mail-proxy-crypto`, права `0640`). При повторном **интерактивном** запуске установщика по умолчанию подставляется сохранённое значение. При запуске **без TTY** установщик **не спрашивает**: если файла ещё нет, HSTS считается выключенным и файл не создаётся; если файл есть — используется сохранённый выбор.

Заголовок добавляется **только** когда намерение `enabled` **и** сертификат «действующий» по правилам установщика:

| Режим TLS | HSTS |
|-----------|------|
| certbot (Let's Encrypt) | допускается |
| существующие файлы | допускается, если срок не истёк, имя **первого** сертификата в PEM совпадает с `server_name` панели (как у nginx), промежуточные сертификаты из того же файла участвуют в проверке цепочки, корневой CA — в системном хранилище доверия (см. `openssl verify`) |
| самоподписанный | **не** добавляется; установщик сообщает, что выбор оператора игнорируется |

Установщик меняет **только** vhost панели (`/etc/nginx/sites-available/mail-proxy.conf`), не трогает глобальный `mail-proxy.conf` в `conf.d` и не меняет сниппеты iRedMail.

**Проверка на хосте:**

```bash
curl -skI "https://<hostname-панели>/index.php?action=login" | grep -i strict-transport
nginx -T 2>/dev/null | grep -i strict-transport
```

Чтобы **отключить** HSTS после включения: повторный интерактивный запуск `./delta-transit-install.sh`, ответ «нет» на вопрос HSTS (или удалите строку заголовка вручную **не рекомендуется** — предпочтительнее переустановщик).

**Обновление / расхождение заголовков:** повторный прогон установщика пересоздаёт vhost панели с актуальными заголовками SEC-12 и условным HSTS. Глобальные блоки iRedMail/nginx установщик не правит; в `nginx -T` могут остаться другие `add_header` (в т.ч. устаревший HSTS) в **других** `server`:

```bash
nginx -T 2>/dev/null | grep -i -E 'x-frame|referrer|strict-transport'
```

Не оставляйте резервные копии vhost в `/etc/nginx/sites-available` или `sites-enabled` с тем же `server_name`, что у панели — установщик остановится с конфликтом имён (игнорируются только файлы `*.bak_*`).

## 3.6. Проверка после установки

### Быстрая проверка сервисов

```bash
systemctl status mail-proxy mariadb nginx postfix dovecot
```

### Регрессионный скрипт

```bash
chmod +x scripts/verify-install-regression.sh
bash scripts/verify-install-regression.sh
```

Скрипт не записывает в live `/etc/mail-proxy/db.conf` (проверка `CHANGE_ME` — только на копии во временном каталоге).

Ожидается вывод `[PASS]` по всем пунктам. При `[FAIL]` — см. [07-troubleshooting.md](07-troubleshooting.md).

Проверки наличия `panel_login_attempts` и столбца `must_change_password` подключаются к MariaDB через **`mysql --defaults-file=<временный cnf>`** (учётные данные из `/etc/mail-proxy/db.conf`). Такой режим **не** подмешивает `/root/.my.cnf` оператора — переименовывать `.my.cnf` перед прогоном **не требуется**.

### Проверка панели

Откройте в браузере с машины из локальной сети:

```
https://<hostname-панели>/index.php?action=login
```

Войдите учётной записью **master**, созданной установщиком (см. §3.3). Без активного master форма входа покажет жёлтое предупреждение — повторно запустите `delta-transit-install.sh` интерактивно или выполните ручной seed (см. [05-web-panel.md](05-web-panel.md) §5.2).

### TLS-сертификат панели (фаза Nginx)

При **интерактивной** установке (есть TTY) в фазе Nginx установщик предлагает источник сертификата:

```
TLS certificate source:
  1) self-signed (default, test/lab only)
  2) existing certificate files (prompt for paths)
  3) certbot / Let's Encrypt (<hostname> resolves to a public IP)   # только если A-запись указывает на публичный IPv4
```

- **1 — self-signed (по умолчанию):** сертификат в `/etc/ssl/certs/mail-proxy.crt` и ключ в `/etc/ssl/private/mail-proxy.key`; браузер предупредит — для пилота это нормально.
- **2 — существующие файлы:** установщик запросит пути к `fullchain`/`cert` и `privkey`.
- **3 — certbot / Let's Encrypt:** доступен, если hostname панели (из `APP_BASE_URL`) резолвится в **публичный** IPv4; при отсутствии `certbot` установщик может предложить установку через `apt`. Выпуск через standalone HTTP-01 (Nginx на время останавливается). При сбое — откат к запросу путей существующего сертификата или к self-signed.

Без TTY (pipe, CI) установщик **не задаёт** этот вопрос и применяет self-signed или переиспользует файлы по путям по умолчанию (`SSL_MODE=self-signed` / `existing` в отчёте установки).

Для production с публичным DNS предпочтительны **certbot** (вариант 3) или корпоративный CA (вариант 2).

**Клиентский IP и lockout (SEC-10):** vhost панели, который пишет установщик, передаёт в PHP-FPM параметр `HTTP_X_REAL_IP` из `$remote_addr` nginx, а `HTTP_X_FORWARDED_FOR` — из `$proxy_add_x_forwarded_for` (к уже существующей цепочке добавляется адрес клиента, а не подставляется только `$remote_addr`). Это нужно, когда перед панелью стоит локальный reverse proxy (`REMOTE_ADDR` = loopback): `getClientIp()` тогда берёт первый допустимый адрес из `HTTP_X_REAL_IP` или, если его нет, из `HTTP_X_FORWARDED_FOR` (см. `web/includes/helpers.php`); при прямом доступе из LAN `getClientIp()` возвращает `REMOTE_ADDR`. Счётчик SEC-10 в БД привязан к паре «логин + IP» по результату `getClientIp()`.

---

## 3.7. Типичные проблемы при установке

### Ошибка владельца или определения каталога хранения

```
Refusing to harden /path/to/store until ownership is vmail:vmail (found …)
```
или
```
Mail store detection failed: …
```

**Причина:** узел хранения определяется по iRedMail (`virtual_mailbox_maps.cf` → SQL `storagebasedirectory`/`storagenode`) и сверяется с `doveadm user -f home` для существующих ящиков. Верхний `/var/vmail` **не** требуется от `vmail` и **не** усиливается.  
**Жёсткая остановка:** `fatal()` в фазе UsersGroups, пока каталог не определён однозначно и владелец обнаруженного узла не совпадает с `doveconf mail_uid` / `mail_gid`.

**Действие:**

1. `doveconf -h mail_uid mail_gid`; убедитесь, что Dovecot запущен и ящики есть в `vmail.mailbox`
2. При ошибке определения: проверьте `/etc/postfix/mysql/virtual_mailbox_maps.cf`, доступ к БД `vmail`, вывод `doveadm user -f home user@domain`
3. При ошибке владельца: исправьте **обнаруженный** каталог узла (не обязательно `/var/vmail`) по документации iRedMail
4. **Полностью перезапустите** `./delta-transit-install.sh`

Установщик **не** выполняет `chown` на существующем хранилище автоматически.

### Конфликт Nginx

Инсталлятор проверяет конфликты `server_name`. При `NGINX_CONFLICTS=yes` просмотрите существующие сайты в `/etc/nginx/sites-enabled/`.

### Placeholder URL

`APP_BASE_URL` не может остаться `https://mail-proxy.local` — укажите реальный HTTPS-URL при установке.

---

## 3.8. Обновление уже установленного хоста (in-place)

Повторный запуск `./delta-transit-install.sh` на сервере с существующей БД `mail_proxy`:

| Компонент | Поведение |
|-----------|-----------|
| Учётная запись `mail_proxy` и `db.conf` | Если оба уже существуют и `db.conf` содержит непустой `db.db_pass`, пароль и файл `db.conf` остаются без изменений. Переменная `PARAM_DB_PASS` — внутреннее состояние установщика, она всегда сбрасывается при запуске и не является каналом передачи пароля через окружение; если при вызове исходных функций её установили явно, существующая установка останавливается. Отсутствующий, пустой или нечитаемый `db.db_pass`, а также существование только учётной записи или только файла считаются несогласованным состоянием: установщик останавливается до последующих действий фазы Database и сообщает, что нужно восстановить корректную отсутствующую часть из резервной копии либо удалить оставшуюся часть для чистой установки. |
| `schema.sql` | **Не импортируется**, если в БД уже есть таблицы (`schema_already_installed`) |
| `panel_admins` | `CREATE TABLE IF NOT EXISTS` от учётной записи приложения в фазе Database |
| `panel_login_attempts` (DAT-18 / SEC-10) | Файл `migrations/007_panel_login_attempts.sql` применяется **от root MariaDB** в фазе Database к **`DB_NAME`** (idempotent, только `CREATE TABLE IF NOT EXISTS`; в SQL нет `USE …`) |
| `panel_admins.must_change_password` (DAT-9 / SEC-11) | Файл `migrations/008_panel_admins_must_change_password.sql` применяется **от root MariaDB** в фазе Database к **`DB_NAME`** (idempotent, `ADD COLUMN IF NOT EXISTS`; в SQL нет `USE …`) |
| `clients.referent_id` (DAT-11) | Файл `migrations/009_clients_referent_id_restrict.sql` применяется **от root MariaDB** в фазе Database к **`DB_NAME`** (idempotent, замена FK на `ON DELETE RESTRICT`) |
| Свежая установка | Таблица также создаётся из `schema.sql`; повторное применение `007`/`008`/`009` безопасно |

Если обновляете **только** PHP-панель (`rsync web/`) без повторного установщика, таблица может отсутствовать. **Предпочтительно:** повторный интерактивный прогон `./delta-transit-install.sh` (фаза Database применит `007`/`008`/`009` от root через тот же механизм `--defaults-file`, что и при установке).

Ручной SQL — только если установщик запустить нельзя. Имя БД — как в `/etc/mail-proxy/db.conf`, ключ `db_name`. **Не** передавайте пароль root через `-p` в argv (виден в `ps`); используйте файл параметров клиента `0600`:

```bash
DB_NAME="$(python3 -c "import configparser; c=configparser.ConfigParser(); c.read('/etc/mail-proxy/db.conf'); print(c['db']['db_name'])")"
ROOT_CNF="$(mktemp)"
chmod 600 "$ROOT_CNF"
# Заполните [client] user=root и password=… (как в iRedMail/MariaDB), затем:
mysql --defaults-file="$ROOT_CNF" "$DB_NAME" < migrations/007_panel_login_attempts.sql
mysql --defaults-file="$ROOT_CNF" "$DB_NAME" < migrations/008_panel_admins_must_change_password.sql
mysql --defaults-file="$ROOT_CNF" "$DB_NAME" < migrations/009_clients_referent_id_restrict.sql
rm -f "$ROOT_CNF"
```

Учётная запись панели по DAT-20 **не обязана** иметь `CREATE TABLE` / `ALTER`; без таблицы `panel_login_attempts` вход **fail-closed** по SEC-10; без столбца `must_change_password` авторизационные запросы к `panel_admins` **fail-closed** (DAT-9). Резервный путь в PHP (`ensurePanelLoginAttemptsSchema()`, `ensurePanelAdminsMustChangePasswordColumn()`) пытается создать объект, если у пользователя БД есть право; иначе — сообщение в `web_admin.log` и отказ.

Проверка после обновления (пароль учётной записи приложения — **не** в argv; из `db.conf` в `0600` cnf):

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
mysql --defaults-file="$APP_CNF" mail_proxy -e "SHOW TABLES LIKE 'panel_login_attempts';"
mysql --defaults-file="$APP_CNF" mail_proxy -e "SHOW COLUMNS FROM panel_admins LIKE 'must_change_password';"
rm -f "$APP_CNF"
chmod +x scripts/verify-install-regression.sh
bash scripts/verify-install-regression.sh
```

Ручной SQL от имени `mail_proxy` **без** установщика (если пароль не в `db.conf`, а только в голове): `umask 077`; `read -rs` для пароля; `printf` / Python с **двойными кавычками** вокруг `password=`; `mysql --defaults-file=…`; удалить файл:

```bash
umask 077
APP_CNF="$(mktemp)"
chmod 600 "$APP_CNF"
read -rsp "mail_proxy DB password: " _MP_PASS
echo
MYSQL_CNF_PASS="$_MP_PASS" python3 - "$APP_CNF" mail_proxy <<'PY'
import os
import sys

def cv(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'

password = os.environ.pop("MYSQL_CNF_PASS", "")
with open(sys.argv[1], "w", encoding="utf-8") as f:
    f.write("[client]\n")
    f.write(f"user={cv(sys.argv[2])}\n")
    f.write(f"password={cv(password)}\n")
PY
mysql --defaults-file="$APP_CNF" mail_proxy -e "SELECT 1;"
rm -f "$APP_CNF"
```

---

## 3.9. Режимы только валидации

Для повторной проверки без переустановки:

```bash
# Только фаза validation
DELTA_VALIDATION_ONLY=1 ./delta-transit-install.sh

# Проверка runtime-лога демона
DELTA_VALIDATION_LOG_ONLY=1 ./delta-transit-install.sh
```

---

## 3.10. Следующие шаги

1. Настройте референтов в панели — [05-web-panel.md](05-web-panel.md)
2. Пройдите чек-лист — [10-deployment-checklist.md](10-deployment-checklist.md)
3. Настройте резервное копирование — [09-backup-restore.md](09-backup-restore.md)

---

*Предыдущий: [02-requirements.md](02-requirements.md) · Следующий: [04-configuration.md](04-configuration.md)*
