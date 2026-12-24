# DELTA-transit — руководство оператора

**Версия:** 4.3  
**Аудитория:** системные администраторы — установка, настройка и ежедневная эксплуатация на реальном хосте.

Этот каталог — **единственный источник** формального руководства администратора: главы в Markdown (01–10) и сборка PDF из них.

| Документ | Назначение |
|----------|------------|
| [../DELTA_transit_admin_guide.pdf](../DELTA_transit_admin_guide.pdf) | Формальный справочник администратора (PDF, собран из этого каталога) |
| [../SPEC.md](../SPEC.md) | Авторитетный источник требований (`docs/SPEC.md`, SPEC §0.1 и решение D-00: единственный якорь) |
| [../DELTA-transit_anchor.md](../DELTA-transit_anchor.md) | Указатель; не задаёт требований (прежнее обозначение v4.4 — история) |
| [../Ckeck-list_00.md](../Ckeck-list_00.md) | Исторический чек-лист пилота (может отставать от кода) |

> **Расхождение с требованиями:** если код или скрипты установки (`delta-transit-install.sh`, `configure_limits.sh`) расходятся с `docs/SPEC.md`, расхождение записывается в реестр расхождений (раздел 13) и не исправляется молча. Требования задаёт `docs/SPEC.md`.

---

## Карта документов

| № | Документ | Когда читать |
|---|----------|--------------|
| 1 | [01-overview.md](01-overview.md) | Первое знакомство: что делает система, из чего состоит |
| 2 | [02-requirements.md](02-requirements.md) | Перед подготовкой сервера |
| 3 | [03-installation.md](03-installation.md) | Пошаговая установка |
| 4 | [04-configuration.md](04-configuration.md) | Файлы конфигурации, БД, лимиты |
| 5 | [05-web-panel.md](05-web-panel.md) | Панель, вход оператора, OAuth2 |
| 6 | [06-operations.md](06-operations.md) | Логи, перезапуск, обновления |
| 7 | [07-troubleshooting.md](07-troubleshooting.md) | Типичные ошибки |
| 8 | [08-security.md](08-security.md) | Безопасность, allow-list + аутентификация |
| 9 | [09-backup-restore.md](09-backup-restore.md) | Резервное копирование |
| 10 | [10-deployment-checklist.md](10-deployment-checklist.md) | Чек-лист перед пилотом |

---

## Сборка PDF

На хосте с Pango/Cairo (типичный Ubuntu 24.04):

```bash
pip install markdown weasyprint
./docs/build_admin_guide.sh
```

Результат: `docs/DELTA_transit_admin_guide.pdf` (главы `01-overview.md` … `10-deployment-checklist.md` в порядке номера, оглавление и нумерация страниц, шрифты DejaVu для кириллицы). На титульном листе указаны версия руководства, дата сборки и **тестируемый коммит кода** `53eabd5` (`53eabd57e7014008ed03c0ae3863f053b029aec4`).

Диаграммы: в главах используются только таблицы и блоки кода; отдельной визуализации mermaid/ASCII в PDF нет.

---

## Быстрый старт

1. [02-requirements.md](02-requirements.md) — подготовьте iRedMail-хост.
2. [03-installation.md](03-installation.md) — архив поставки и `delta-transit-install.sh` (создаст master панели).
3. При необходимости [03-installation.md](03-installation.md) §3.5 — `configure_limits.sh` (интерактивно).
4. [05-web-panel.md](05-web-panel.md) — вход и настройка референтов.
5. [10-deployment-checklist.md](10-deployment-checklist.md) — GO/NO-GO перед пользователями.
