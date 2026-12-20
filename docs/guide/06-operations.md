# 6. Эксплуатация и обслуживание

## 6.1. Ежедневные задачи администратора

| Задача | Частота | Команда / место |
|--------|---------|-----------------|
| Проверка статуса демона | Ежедневно | `systemctl status mail-proxy` |
| Просмотр ошибок в логе | Ежедневно | `tail -100 /var/log/mail-proxy/mail-proxy-daemon.log` |
| Мониторинг диска | Ежедневно | `df -h /var/vmail /var/log` |
| Проверка панели | По необходимости | `monitor.php` |
| Ротация логов | Автоматически | logrotate (ежедневно) |
| Очистка журнала прохождения (>1 год) | Ежедневно (systemd timer) | `mail-proxy-journal-purge.timer` → `/usr/local/bin/purge_mail_passage_journal.py` |

---

## 6.2. Управление сервисом mail-proxy

```bash
# Статус
systemctl status mail-proxy

# Перезапуск (после изменения db.conf или кода демона)
systemctl restart mail-proxy

# Остановка (почта не будет проксироваться)
systemctl stop mail-proxy

# Просмотр журнала systemd
journalctl -u mail-proxy -f
```

**Комментарий:** при `restart` активные IMAP/SMTP-сессии завершаются с таймаутом до 60 с (`TimeoutStopSec`). Письма в локальных очередях демона (в памяти) могут быть потеряны — для планового обслуживания выбирайте время низкой нагрузки.

---

## 6.3. Логи

| Файл | Кто пишет | Содержимое |
|------|-----------|------------|
| `/var/log/mail-proxy/mail-proxy-daemon.log` | Python-демон | IMAP/SMTP, OAuth refresh, ошибки |
| `/var/log/mail-proxy/web_admin.log` | PHP-панель | Админ-действия, CSRF, OAuth |
| `journalctl -u mail-proxy` | systemd | stdout/stderr при старте |

### Полезные фильтры

```bash
# Ошибки за сегодня
grep -i error /var/log/mail-proxy/mail-proxy-daemon.log | tail -50

# OAuth обновление токенов
grep -i oauth /var/log/mail-proxy/mail-proxy-daemon.log | tail -20

# Пропуск больших писем
grep "IMAP size skip" /var/log/mail-proxy/mail-proxy-daemon.log | tail -10
```

### Ротация

Конфиг: `/etc/logrotate.d/mail-proxy` (из `logrotate-mail-proxy`). Хранение 30 дней, сжатие gzip.

---

## 6.4. Обновление демона

1. Остановите сервис (опционально): `systemctl stop mail-proxy`
2. Скопируйте `mail-proxy-daemon.py` и модули времени выполнения в `/usr/local/bin/` (каталог установленного демона). Набор модулей должен совпадать с массивом `DAEMON_RUNTIME_MODULES` в `delta-transit-install.sh`. Владелец `root:root`: демон — режим `0755`, каждый модуль — `0644`.

```bash
cp mail-proxy-daemon.py /usr/local/bin/mail-proxy-daemon.py
chmod 0755 /usr/local/bin/mail-proxy-daemon.py
chown root:root /usr/local/bin/mail-proxy-daemon.py
for module in \
    relationship_lookup.py \
    relationship_routing.py \
    message_rebuild.py \
    attachment_policy.py \
    mail_passage_journal.py \
    mail_disposal.py \
    referent_notify.py
do
    cp "$module" "/usr/local/bin/$module"
    chmod 0644 "/usr/local/bin/$module"
    chown root:root "/usr/local/bin/$module"
done
```

3. При изменении зависимостей:

```bash
/opt/delta-transit/venv/bin/pip install -r /path/to/requirements.txt
```

4. `systemctl start mail-proxy`
5. Проверьте лог и `scripts/verify-install-regression.sh`

---

## 6.5. Обновление веб-панели

```bash
rsync -a /path/to/Proxy_Email/web/ /var/www/mail-proxy/
# Сохраните config.php с правильным APP_BASE_URL
chown -R root:root /var/www/mail-proxy
find /var/www/mail-proxy -type f -exec chmod 644 {} \;
systemctl reload php*-fpm nginx
```

Не перезаписывайте `config.php` без бэкапа — в нём `APP_BASE_URL`.

После деплоя lockout (PR #137 / issue #136) на хосте **без** повторного установщика убедитесь, что таблица `panel_login_attempts` существует (см. [03-installation.md](03-installation.md) §3.8). Иначе вход в панель fail-closed.

---

## 6.6. Добавление нового референта в production

1. Создайте референта в панели (имя; локальный ящик на уровне референта не обязателен)
2. Для **каждого** клиента: создайте физические ящики в iRedMail (`local_client` + `local_referent`) и внешний аккаунт
3. На вкладке «Клиенты» заполните четыре адреса связи и `local_client_maildir`
4. Тест входящего: письмо с `From=external_client` на внешний аккаунт связи → локальный `local_referent_email` этой связи
5. Тест исходящего: письмо в `local_client_maildir/new` этой связи → внешний SMTP аккаунта связи

---

## 6.7. Мониторинг ресурсов

```bash
# Память демона
ps aux | grep mail-proxy-daemon

# Открытые файлы (при проблемах с лимитом)
ls -l /proc/$(pgrep -f mail-proxy-daemon)/fd | wc -l

# Размер логов
du -sh /var/log/mail-proxy/
```

При нехватке RAM уменьшите нагрузку (меньше активных референтов) или увеличьте RAM. Изменение `IMAP_WORKER_COUNT` — только с тестированием.

---

## 6.8. Плановое обслуживание MariaDB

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
mysqlcheck --defaults-file="$APP_CNF" mail_proxy
rm -f "$APP_CNF"
```

Перед major-обновлением MariaDB — полный бэкап (см. [09-backup-restore.md](09-backup-restore.md)).

---

## 6.8a. Журнал прохождения писем (retention)

Таблица `mail_passage_journal` хранит записи **1 год** (ADR-001). Debug-лог демона ротируется отдельно (`logrotate-mail-proxy`, 30 дней) и **не** является источником аудита.

Установщик включает `mail-proxy-journal-purge.timer` (ежедневно **03:15** по локальному времени сервера, `RandomizedDelaySec=900`). См. также [09-backup-restore.md](09-backup-restore.md).

```bash
systemctl list-timers --all | grep mail-proxy-journal-purge
systemctl start mail-proxy-journal-purge.service
journalctl -u mail-proxy-journal-purge.service -n 50 --no-pager
```

Проверка без удаления: `/opt/delta-transit/venv/bin/python3 /usr/local/bin/purge_mail_passage_journal.py --dry-run`.

Если у пользователя БД демона нет права `DELETE` на `mail_passage_journal`, выдайте его вручную (свежая установка — `ALL PRIVILEGES` на базу).

Проверка панели: `/relationship-status.php` (прохождение + нестандартные события).

---

## 6.9. Проверка почтового потока вручную

### Входящий

```bash
# Лог демона в реальном времени
tail -f /var/log/mail-proxy/mail-proxy-daemon.log
# Отправьте тест на внешний ящик, смотрите записи IMAP poll / deliver
```

### Исходящий

```bash
# Проверка очереди Postfix (локальная доставка в outbox)
mailq
# Создайте файл в tmp/new/ Maildir и смотрите SMTP worker в логе
```

---

## 6.10. Регрессионная проверка

После любых значительных изменений:

```bash
./scripts/verify-install-regression.sh
```

Все пункты должны быть `[PASS]`.

Скрипт **читает** live `/etc/mail-proxy/db.conf` (в т.ч. для проверки MariaDB и плейсхолдера `CHANGE_ME`), но **не записывает** в этот файл: проверка отказа демона при `CHANGE_ME` выполняется на копии во временном каталоге (режим `umask 077`).

---

*Предыдущий: [05-web-panel.md](05-web-panel.md) · Следующий: [07-troubleshooting.md](07-troubleshooting.md)*


---

## 6.8. Формат входящих писем от клиента (PROMPT-79.2d)

Клиент (внешний адрес) должен соблюдать:

1. **Вложения:** до **20** частей с `Content-Disposition: attachment`
   (21 и более — письмо целиком отклоняется, код `too_many_attachments`).
2. **Разрешённые расширения:** архивы (`zip`, `rar`, `7z`, … как в
   `APPROVED_ARCHIVE_EXTENSIONS`) и изображения (`jpg`, `jpeg`, `png`,
   `gif`, `webp`, `bmp`, `tif`, `tiff`, `heic`, `avif`, `ico`). **SVG
   запрещён.** Проверка только по расширению имени файла (содержимое не
   анализируется).
3. **Тема письма (Subject), если есть архивы:**
   - ровно имена архивных вложений через запятую, **в любом порядке**;
   - имена изображений и прочих файлов в Subject **не указываются**;
   - регистр не важен; расширение — часть имени;
   - при N=1 архиве Subject = имя этого файла;
   - при письме **только из изображений** тема не проверяется.
4. **Запрещённые расширения** не доставляются референту; в панели
   (нестандартные события) появляются строки `event_type=skipped` с
   причиной `disallowed_extension` и именем файла в `detail`.
5. **Дубликаты возможны** (at-least-once): при частичном сбое SMTP и
   повторе клиент может увидеть повторную доставку — это допустимо.
6. Входящие из интернета при браковке **молчаливы** (без уведомления
   клиенту). Что сказать клиенту по коду:

| Код | Смысл для клиента |
|-----|-------------------|
| `zero_attachments` | Нужно приложить файл. Исключение: входящее письмо без вложений, тема которого начинается с шаблона из `subject_templates`, доставляется референту как подтверждение получения — см. [04-configuration.md](04-configuration.md) §4.12 |
| `too_many_attachments` | Не более 20 вложений в одном письме |
| `subject_mismatch` | Тема должна состоять только из имён архивов через запятую |
| `disallowed_extension` | Неподдерживаемый тип файла (или все части запрещены) |
| `missing_filename` | Вложению нужно имя файла |
| `nested_message` | Пересылка письмом (вложение `message/rfc822`) не принимается — отправьте файл напрямую, не «переслать как вложение» |

Имена файлов вложений не содержат запятых: запятая служит разделителем имён в теме; если в письме несколько архивов и имя одного из них содержит запятую, письмо не проходит проверку темы.

Миграция журнала: `migrations/005_mail_passage_journal_skipped.sql`
(событие `skipped`, колонка `detail` до 1024 символов; длинные списки
имён обрезаются приложением с суффиксом `...`).


### PROMPT-79.2e — inline, missing_filename, порядок dispose

- **Картинки-вложения** (`Content-Disposition: attachment`) принимаются;
  **inline**-картинки/логотипы без attachment-вложения → письмо бракуется
  (`zero_attachments`). Клиенты, отправляющие файлы только как inline,
  блокируются намеренно.
- **`missing_filename`:** вложение без имени файла не доставляется; в панели
  — skipped/disposed с этой причиной. Сказать клиенту: задать имя файла
  вложению.
- **Порядок IMAP при утилизации:** journal INSERT → STORE `\Seen` →
  `\Deleted`+EXPUNGE (единый helper). После успешной доставки всех
  писем исходное письмо тоже удаляется из внешнего ящика (сначала строки
  журнала, затем `\Seen` → `\Deleted` → EXPUNGE по UID).
- **Миграция 005 до деплоя:** колонка `detail` обязательна для INSERT
  демона. Применять `migrations/005_mail_passage_journal_skipped.sql`
  **до** обновления/рестарта демона, иначе все записи журнала падают и
  письма зависают UNSEEN (fail-closed). Откат: старый демон совместим со
  схемой после 005.

### PROMPT-79.2i — вложенное письмо (message/rfc822)

- Входящее вложение с `Content-Type: message/rfc822` и
  `Content-Disposition: attachment` **не доставляется**: журнал
  `skipped` + `disposed` с причиной `nested_message`, затем источник
  помечается `\Seen` и удаляется (как при других inbound dispose).
- Inline / без disposition — **не считается вложением** (как E1);
  письмо только из такой части → `zero_attachments`.
- Сказать клиенту: **отправьте файл архивом/картинкой, а не
  пересылкой письма** (forward-as-attachment).
- **Не «poison»:** бесконечный UNSEEN re-poll без журнала остаётся
  только для **malformed MIME** и прочих parse/error путей (не для
  корректного `message/rfc822`).

