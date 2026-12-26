#!/usr/bin/env python3
"""Send-only test mail client for Proxy_Email acceptance testing (Windows/Linux)."""

from __future__ import annotations

import tkinter as tk
from tkinter import messagebox, scrolledtext, ttk
from typing import Any, Dict, Optional

from builders import DEFAULT_OVERSIZE_BYTES, build_message, scenario_panel_meta
from scenarios import SCENARIOS, scenario_by_id, scenarios_for_tab
from settings_store import load_settings, save_settings
from delivery import ImapAppendFailed, deliver_client_message
from transport import MailAccount, send_smtp, test_connection
from sent_store import resolve_sent_dir, save_sent_copy


class MailTesterApp:
    def __init__(self) -> None:
        self.window = tk.Tk()
        self.window.title('Proxy Mail Tester')
        self.settings = load_settings()
        self._passwords: Dict[str, str] = {}
        self._loading = True
        self._build_ui()
        self._load_into_form()
        self._loading = False

    def _build_ui(self) -> None:
        nb = ttk.Notebook(self.window)
        nb.pack(fill=tk.BOTH, expand=True, padx=6, pady=6)
        self.tab_client = ttk.Frame(nb)
        self.tab_referent = ttk.Frame(nb)
        nb.add(self.tab_client, text='Клиент')
        nb.add(self.tab_referent, text='Референт')
        self._build_tab(self.tab_client, 'client')
        self._build_tab(self.tab_referent, 'referent')
        opt = ttk.Frame(self.window)
        opt.pack(fill=tk.X, padx=6)
        self.var_self_signed = tk.BooleanVar(value=bool(self.settings.get('allow_self_signed')))
        ttk.Checkbutton(
            opt,
            text='Разрешить самоподписанный сертификат (небезопасно)',
            variable=self.var_self_signed,
            command=self._save_from_form,
        ).pack(side=tk.LEFT)
        global_row = ttk.LabelFrame(self.window, text='Параметры сценариев')
        global_row.pack(fill=tk.X, padx=6, pady=4)
        ttk.Label(global_row, text='Размер письма (байт):').grid(row=0, column=0, sticky=tk.W)
        self.entry_oversize = ttk.Entry(global_row, width=16)
        self.entry_oversize.grid(row=0, column=1, sticky=tk.W, padx=4)
        self.entry_oversize.bind('<FocusOut>', lambda _e: self._refresh_scenario_panels())
        ttk.Label(global_row, text='Префикс шаблона темы:').grid(row=0, column=2, sticky=tk.W)
        self.entry_template = ttk.Entry(global_row, width=12)
        self.entry_template.grid(row=0, column=3, sticky=tk.W, padx=4)
        self.entry_template.bind('<FocusOut>', lambda _e: self._refresh_scenario_panels())
        ttk.Label(global_row, text='Папка отправленных:').grid(row=1, column=0, sticky=tk.W, pady=2)
        self.entry_sent_dir = ttk.Entry(global_row, width=40)
        self.entry_sent_dir.grid(row=1, column=1, columnspan=2, sticky=tk.EW, padx=4, pady=2)
        ttk.Button(global_row, text='Открыть папку', command=self._open_sent_folder).grid(
            row=1, column=3, sticky=tk.W, padx=4, pady=2
        )
        global_row.columnconfigure(1, weight=1)
        self.log = scrolledtext.ScrolledText(self.window, height=12, state=tk.DISABLED)
        self.log.pack(fill=tk.BOTH, expand=True, padx=6, pady=4)

    def _build_tab(self, parent: ttk.Frame, tab_key: str) -> None:
        frm = ttk.Frame(parent, padding=6)
        frm.pack(fill=tk.BOTH, expand=True)
        fields = [
            ('host', 'Сервер SMTP'),
            ('port', 'Порт'),
            ('login', 'Логин'),
            ('to', 'Кому (To)'),
        ]
        self._widgets: Dict[str, Dict[str, Any]] = getattr(self, '_widgets', {})
        self._widgets[tab_key] = {}
        row = 0
        for key, label in fields:
            ttk.Label(frm, text=label).grid(row=row, column=0, sticky=tk.W, pady=2)
            ent = ttk.Entry(frm, width=48)
            ent.grid(row=row, column=1, columnspan=2, sticky=tk.EW, pady=2)
            self._widgets[tab_key][key] = ent
            row += 1
        ttk.Label(frm, text='Шифрование').grid(row=row, column=0, sticky=tk.W)
        enc = ttk.Combobox(frm, values=['starttls', 'ssl', 'plain'], width=12, state='readonly')
        enc.grid(row=row, column=1, sticky=tk.W)
        self._widgets[tab_key]['encryption'] = enc
        row += 1
        ttk.Label(frm, text='Пароль').grid(row=row, column=0, sticky=tk.W)
        pw = ttk.Entry(frm, width=48, show='*')
        pw.grid(row=row, column=1, columnspan=2, sticky=tk.EW)
        self._widgets[tab_key]['password'] = pw
        row += 1
        if tab_key == 'client':
            ttk.Label(frm, text='From (для неизвестного отправителя)').grid(
                row=row, column=0, sticky=tk.W
            )
            fo = ttk.Entry(frm, width=48)
            fo.grid(row=row, column=1, columnspan=2, sticky=tk.EW)
            self._widgets[tab_key]['from_override'] = fo
            row += 1
            self.var_imap_append = tk.BooleanVar()
            ttk.Checkbutton(
                frm,
                text='Доставить через IMAP APPEND во входящие референта',
                variable=self.var_imap_append,
            ).grid(row=row, column=0, columnspan=3, sticky=tk.W)
            row += 1
            for key, label in [
                ('referent_imap_host', 'IMAP референта (хост)'),
                ('referent_imap_port', 'IMAP порт'),
                ('referent_imap_login', 'IMAP логин'),
            ]:
                ttk.Label(frm, text=label).grid(row=row, column=0, sticky=tk.W)
                ent = ttk.Entry(frm, width=48)
                ent.grid(row=row, column=1, columnspan=2, sticky=tk.EW)
                self._widgets[tab_key][key] = ent
                row += 1
            ttk.Label(frm, text='IMAP шифрование').grid(row=row, column=0, sticky=tk.W)
            ri_enc = ttk.Combobox(
                frm, values=['ssl', 'starttls', 'plain'], width=12, state='readonly'
            )
            ri_enc.grid(row=row, column=1, sticky=tk.W)
            self._widgets[tab_key]['referent_imap_encryption'] = ri_enc
            row += 1
            ttk.Label(frm, text='IMAP пароль референта').grid(row=row, column=0, sticky=tk.W)
            ripw = ttk.Entry(frm, width=48, show='*')
            ripw.grid(row=row, column=1, columnspan=2, sticky=tk.EW)
            self._widgets[tab_key]['referent_imap_password'] = ripw
            row += 1
        ttk.Label(frm, text='Сценарий').grid(row=row, column=0, sticky=tk.NW)
        sc = ttk.Combobox(frm, width=46, state='readonly')
        sc['values'] = [s.title_ru for s in scenarios_for_tab(tab_key)]
        sc.grid(row=row, column=1, columnspan=2, sticky=tk.EW)
        sc.bind('<<ComboboxSelected>>', lambda _e, t=tab_key: self._on_scenario(t))
        self._widgets[tab_key]['scenario'] = sc
        row += 1
        ttk.Label(frm, text='Что отправляется / ожидаемый результат').grid(
            row=row, column=0, sticky=tk.NW
        )
        info = scrolledtext.ScrolledText(frm, height=16, width=60, state=tk.DISABLED)
        info.grid(row=row, column=1, columnspan=2, sticky=tk.NSEW)
        self._widgets[tab_key]['info'] = info
        row += 1
        btn_row = ttk.Frame(frm)
        btn_row.grid(row=row, column=0, columnspan=3, pady=6)
        ttk.Button(btn_row, text='Проверить соединение', command=lambda t=tab_key: self._test(t)).pack(
            side=tk.LEFT, padx=4
        )
        ttk.Button(btn_row, text='Отправить', command=lambda t=tab_key: self._send(t)).pack(
            side=tk.LEFT, padx=4
        )
        frm.columnconfigure(1, weight=1)

    def _scenario_id_for_tab(self, tab_key: str) -> str:
        title = self._widgets[tab_key]['scenario'].get()
        for s in scenarios_for_tab(tab_key):
            if s.title_ru == title:
                return s.id
        items = scenarios_for_tab(tab_key)
        return items[0].id if items else 'inbound_normal'

    def _current_build_kwargs(self) -> Dict[str, Any]:
        try:
            oversize = int(self.entry_oversize.get().strip())
        except ValueError:
            oversize = DEFAULT_OVERSIZE_BYTES
        return {
            'oversize_bytes': oversize,
            'template_prefix': self.entry_template.get(),
        }

    def _refresh_scenario_panels(self) -> None:
        if getattr(self, '_loading', False):
            return
        for tab_key in ('client', 'referent'):
            self._fill_scenario_panel(tab_key)
        self._save_from_form()

    def _fill_scenario_panel(self, tab_key: str) -> None:
        sid = self._scenario_id_for_tab(tab_key)
        sc = scenario_by_id(sid)
        kwargs = self._current_build_kwargs()
        try:
            raw = build_message(
                sid,
                from_addr='client@example.test',
                to_addr='referent@example.test',
                oversize_bytes=kwargs['oversize_bytes'],
                template_prefix=kwargs['template_prefix'],
            )
            meta = scenario_panel_meta(raw)
        except Exception as exc:
            meta = f'Тема/размер: не удалось собрать письмо ({exc})'
        info: scrolledtext.ScrolledText = self._widgets[tab_key]['info']
        info.configure(state=tk.NORMAL)
        info.delete('1.0', tk.END)
        info.insert(
            tk.END,
            f"Отправка:\n{sc.send_description_ru}\n\n{meta}\n\n"
            f"Ожидаемый результат (RC 9a2c94d):\n{sc.expected_ru}",
        )
        info.configure(state=tk.DISABLED)

    def _on_scenario(self, tab_key: str) -> None:
        self._fill_scenario_panel(tab_key)
        self._save_from_form()

    def _load_into_form(self) -> None:
        for tab_key in ('client', 'referent'):
            sec = self.settings[tab_key]
            w = self._widgets[tab_key]
            for key in ('host', 'port', 'login', 'to'):
                w[key].delete(0, tk.END)
                w[key].insert(0, str(sec.get(key, '')))
            w['encryption'].set(sec.get('encryption', 'starttls'))
            if tab_key == 'client':
                w['from_override'].delete(0, tk.END)
                w['from_override'].insert(0, str(sec.get('from_override', '')))
                self.var_imap_append.set(bool(sec.get('imap_append')))
                for key in (
                    'referent_imap_host',
                    'referent_imap_port',
                    'referent_imap_login',
                ):
                    w[key].delete(0, tk.END)
                    w[key].insert(0, str(sec.get(key, '')))
                w['referent_imap_encryption'].set(sec.get('referent_imap_encryption', 'ssl'))
            last = self.settings.get(
                f'last_scenario_{tab_key}', scenarios_for_tab(tab_key)[0].id
            )
            for s in scenarios_for_tab(tab_key):
                if s.id == last:
                    w['scenario'].set(s.title_ru)
                    break
            else:
                w['scenario'].current(0)
            self._on_scenario(tab_key)
        self.entry_oversize.delete(0, tk.END)
        self.entry_oversize.insert(0, str(self.settings.get('oversize_bytes', 0)))
        self.entry_template.delete(0, tk.END)
        self.entry_template.insert(0, str(self.settings.get('template_prefix', 'Re: ')))
        self.entry_sent_dir.delete(0, tk.END)
        self.entry_sent_dir.insert(0, str(self.settings.get('sent_folder', 'sent')))

    def _save_from_form(self) -> None:
        if getattr(self, '_loading', False):
            return
        for tab_key in ('client', 'referent'):
            w = self._widgets[tab_key]
            sec = self.settings[tab_key]
            for key in ('host', 'port', 'login', 'to', 'encryption'):
                sec[key] = w[key].get() if key != 'encryption' else w['encryption'].get()
            if tab_key == 'client':
                sec['from_override'] = w['from_override'].get()
                sec['imap_append'] = bool(self.var_imap_append.get())
                for key in (
                    'referent_imap_host',
                    'referent_imap_port',
                    'referent_imap_login',
                    'referent_imap_encryption',
                ):
                    sec[key] = (
                        w[key].get()
                        if key != 'referent_imap_encryption'
                        else w['referent_imap_encryption'].get()
                    )
            self.settings[f'last_scenario_{tab_key}'] = self._scenario_id_for_tab(tab_key)
        self.settings['allow_self_signed'] = bool(self.var_self_signed.get())
        try:
            self.settings['oversize_bytes'] = int(self.entry_oversize.get().strip())
        except ValueError:
            pass
        self.settings['template_prefix'] = self.entry_template.get()
        self.settings['sent_folder'] = self.entry_sent_dir.get().strip() or 'sent'
        save_settings(self.settings)

    def _account_from_tab(self, tab_key: str) -> MailAccount:
        w = self._widgets[tab_key]
        allow = bool(self.var_self_signed.get())
        return MailAccount(
            host=w['host'].get().strip(),
            port=int(w['port'].get().strip() or '587'),
            encryption=w['encryption'].get(),
            login=w['login'].get().strip(),
            password=w['password'].get(),
            allow_self_signed=allow,
        )

    def _open_sent_folder(self) -> None:
        import os
        import subprocess
        import sys

        self._save_from_form()
        path = resolve_sent_dir(self.entry_sent_dir.get())
        path.mkdir(parents=True, exist_ok=True)
        if sys.platform == 'win32':
            os.startfile(path)  # type: ignore[attr-defined]
        else:
            subprocess.Popen(['xdg-open', str(path)])

    def _save_after_success(self, raw: bytes, scenario_id: str) -> None:
        try:
            saved = save_sent_copy(raw, scenario_id, self.entry_sent_dir.get())
        except Exception as exc:
            self._append_line(f'Письмо ушло, но сохранить копию не удалось: {exc}')
            return
        self._append_line(f'Сохранено письмо: {saved.eml_path}')
        self._append_line(f'Вложения: {saved.attachments_dir}')
        self._append_line(f'SHA256: {saved.sha256_path}')

    def _append_line(self, text: str) -> None:
        import datetime

        ts = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        self.log.configure(state=tk.NORMAL)
        self.log.insert(tk.END, f'{ts}  {text}\n')
        self.log.see(tk.END)
        self.log.configure(state=tk.DISABLED)

    def _test(self, tab_key: str) -> None:
        self._save_from_form()
        ok, msg = test_connection(self._account_from_tab(tab_key))
        self._append_line(msg)
        if not ok:
            messagebox.showwarning('Соединение', msg)

    def _send(self, tab_key: str) -> None:
        self._save_from_form()
        w = self._widgets[tab_key]
        sid = self._scenario_id_for_tab(tab_key)
        from_addr = w['login'].get().strip()
        if tab_key == 'client' and sid == 'inbound_unknown_sender_hint':
            override = w['from_override'].get().strip()
            if override:
                from_addr = override
        to_addr = w['to'].get().strip()
        if not from_addr or not to_addr:
            messagebox.showerror('Ошибка', 'Укажите логин/From и получателя To.')
            return
        try:
            oversize = int(self.entry_oversize.get().strip())
        except ValueError:
            oversize = DEFAULT_OVERSIZE_BYTES
        raw = build_message(
            sid,
            from_addr=from_addr,
            to_addr=to_addr,
            oversize_bytes=oversize,
            template_prefix=self.entry_template.get(),
        )
        account = self._account_from_tab(tab_key)
        try:
            if tab_key == 'client' and self.var_imap_append.get():
                ref = MailAccount(
                    host=w['referent_imap_host'].get().strip(),
                    port=int(w['referent_imap_port'].get().strip() or '993'),
                    encryption=w['referent_imap_encryption'].get(),
                    login=w['referent_imap_login'].get().strip(),
                    password=w['referent_imap_password'].get(),
                    allow_self_signed=bool(self.var_self_signed.get()),
                )
                _channel, _mid, summary = deliver_client_message(
                    use_imap_append=True,
                    imap_account=ref,
                    smtp_account=account,
                    raw_message=raw,
                    envelope_from=from_addr,
                    envelope_to=to_addr,
                )
                self._append_line(f'IMAP APPEND  {summary}')
                self._save_after_success(raw, sid)
                return
            if tab_key == 'client':
                _channel, mid, summary = deliver_client_message(
                    use_imap_append=False,
                    imap_account=None,
                    smtp_account=account,
                    raw_message=raw,
                    envelope_from=from_addr,
                    envelope_to=to_addr,
                )
            else:
                mid, summary = send_smtp(account, raw, from_addr, to_addr)
            self._append_line(f'Message-ID={mid or "(нет)"}  Ответ: {summary}')
            self._save_after_success(raw, sid)
        except ImapAppendFailed as exc:
            self._append_line(f'IMAP APPEND  {exc}')
            messagebox.showerror('IMAP', str(exc))
        except Exception as exc:
            self._append_line(f'Ошибка отправки: {exc}')
            messagebox.showerror('SMTP', str(exc))

    def run(self) -> None:
        self.window.protocol('WM_DELETE_WINDOW', self._on_close)
        self.window.mainloop()

    def _on_close(self) -> None:
        self._save_from_form()
        self.window.destroy()


def main() -> None:
    MailTesterApp().run()


if __name__ == '__main__':
    main()