# -*- coding: utf-8 -*-
"""Графический редактор каталога «Канская колбаса» (автономный).

Запуск:  python catalog_editor.py
Сборка exe:  build.bat  (PyInstaller)
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from catalog_core import (
    SLUG_RE,
    Workspace,
    format_file_size,
    match_source_base,
    migrate_legacy_workspace,
    translit_slug,
)
from grammar import GrammarError, apply_fixes, check_texts

# --- Необязательная поддержка drag & drop ---------------------------------

try:
    from tkinterdnd2 import DND_FILES, TkinterDnD  # type: ignore
    _HAS_DND = True
except Exception:
    _HAS_DND = False

# --- Проверка Pillow (нужен и для превью, и для webp) ---------------------

try:
    import PIL.Image  # noqa: F401
except ImportError:
    _root = tk.Tk()
    _root.withdraw()
    messagebox.showerror(
        "Не установлена Pillow",
        "Для работы программы нужна библиотека Pillow.\n\n"
        "Установите в командной строке:\n\n    pip install Pillow",
    )
    raise SystemExit(1)

from PIL import Image, ImageTk  # noqa: E402

if _HAS_DND:
    class _Root(TkinterDnD.Tk):
        pass
else:
    class _Root(tk.Tk):
        pass

APP_CONFIG = Path.home() / ".catalog_editor.json"

IMAGE_FILETYPES = [
    ("Изображения", "*.jpg *.jpeg *.png *.webp *.bmp *.tif *.tiff"),
    ("Все файлы", "*.*"),
]
IMAGE_EXTS = (".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff")


def _load_app_cfg() -> dict:
    try:
        return json.loads(APP_CONFIG.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _save_app_cfg(cfg: dict) -> None:
    try:
        APP_CONFIG.write_text(
            json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    except Exception:
        pass


def _app_dir() -> Path:
    """Папка рядом с программой: у exe — его каталог, у скрипта — его каталог."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path(__file__).resolve().parent


def _remember_dir(key: str, path: str | Path) -> None:
    cfg = _load_app_cfg()
    cfg[key] = str(path)
    _save_app_cfg(cfg)


def _recall_dir(key: str) -> str | None:
    """Запомненная папка, если она ещё существует."""
    path = _load_app_cfg().get(key)
    if path and Path(path).exists():
        return path
    return None


def _reveal(path: Path) -> None:
    try:
        if sys.platform == "win32":
            os.startfile(str(path))
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(path)])
        else:
            subprocess.Popen(["xdg-open", str(path)])
    except Exception as exc:
        messagebox.showerror("Ошибка", f"Не удалось открыть папку:\n{exc}")


def _attach_edit_menu(widget, is_text: bool = False):
    """Контекстное меню по правой кнопке: вырезать/копировать/вставить/выделить."""
    menu = tk.Menu(widget, tearoff=0)

    def _act(action: str) -> None:
        try:
            widget.focus_set()
            if action == "cut":
                widget.event_generate("<<Cut>>")
            elif action == "copy":
                widget.event_generate("<<Copy>>")
            elif action == "paste":
                widget.event_generate("<<Paste>>")
            elif action == "select_all":
                if is_text:
                    widget.tag_add("sel", "1.0", "end-1c")
                else:
                    widget.select_range(0, "end")
            elif action == "undo" and is_text:
                widget.edit_undo()
        except tk.TclError:
            pass

    menu.add_command(label="Вырезать", command=lambda: _act("cut"))
    menu.add_command(label="Копировать", command=lambda: _act("copy"))
    menu.add_command(label="Вставить", command=lambda: _act("paste"))
    menu.add_separator()
    menu.add_command(label="Выделить всё", command=lambda: _act("select_all"))
    if is_text:
        menu.add_command(label="Отменить", command=lambda: _act("undo"))

    def _popup(event):
        widget.focus_set()
        menu.tk_popup(event.x_root, event.y_root)

    widget.bind("<Button-3>", _popup)
    widget._ctx_menu = menu  # не дать меню «собраться» сборщиком мусора
    return menu


# ===========================================================================
# Главное окно
# ===========================================================================

class EditorApp(_Root):
    def __init__(self) -> None:
        super().__init__()
        self.title("Редактор каталога «Канская колбаса»")
        self.geometry("1180x740")
        self.minsize(980, 620)

        self.ws: Workspace | None = None
        self.current_key: tuple[str, str] | None = None  # (category_id, slug)
        self.dirty = False
        self._loading = False
        self._suppress_select_once = False
        self._last_cat_id: str | None = None
        self._thumb_ref = None  # ссылка на PhotoImage, чтобы не GC

        self._build_menu()
        self._build_ui()
        self._init_workspace()
        self.protocol("WM_DELETE_WINDOW", self._on_quit)

    # -- интерфейс --------------------------------------------------------

    def _build_menu(self) -> None:
        menubar = tk.Menu(self)

        file_menu = tk.Menu(menubar, tearoff=0)
        file_menu.add_command(label="Открыть рабочую папку…",
                              command=self._ask_workspace)
        file_menu.add_command(label="Показать рабочую папку",
                              command=self._reveal_workspace)
        file_menu.add_separator()
        file_menu.add_command(label="Экспорт в папку…", command=self._export)
        file_menu.add_separator()
        file_menu.add_command(label="Выход", command=self._on_quit)
        menubar.add_cascade(label="Файл", menu=file_menu)

        edit_menu = tk.Menu(menubar, tearoff=0)
        edit_menu.add_command(label="Добавить фото…", command=self._add_photos)
        edit_menu.add_command(label="Заменить фото пачкой…",
                              command=self._batch_replace)
        edit_menu.add_command(label="Категории…", command=self._categories_dialog)
        edit_menu.add_command(label="Проверить грамматику…",
                              command=self._grammar_check)
        edit_menu.add_command(label="Настройки изображений…",
                              command=self._settings_dialog)
        menubar.add_cascade(label="Правка", menu=edit_menu)

        help_menu = tk.Menu(menubar, tearoff=0)
        help_menu.add_command(label="О программе", command=self._about)
        menubar.add_cascade(label="Справка", menu=help_menu)

        self.config(menu=menubar)

    def _build_ui(self) -> None:
        # Панель инструментов
        toolbar = ttk.Frame(self, padding=(8, 6))
        toolbar.pack(fill="x")
        ttk.Button(toolbar, text="Добавить фото…",
                   command=self._add_photos).pack(side="left")
        ttk.Button(toolbar, text="Заменить пачкой…",
                   command=self._batch_replace).pack(side="left", padx=(6, 0))
        ttk.Button(toolbar, text="Экспорт…",
                   command=self._export).pack(side="left", padx=(6, 0))
        ttk.Button(toolbar, text="Категории…",
                   command=self._categories_dialog).pack(side="left", padx=(6, 0))
        ttk.Button(toolbar, text="Грамматика…",
                   command=self._grammar_check).pack(side="left", padx=(6, 0))
        ttk.Button(toolbar, text="Настройки…",
                   command=self._settings_dialog).pack(side="left", padx=(6, 0))
        self.ws_label = ttk.Label(toolbar, text="", foreground="#555")
        self.ws_label.pack(side="right", padx=4)

        # Основная область: дерево | форма
        paned = ttk.Panedwindow(self, orient="horizontal")
        paned.pack(fill="both", expand=True, padx=8, pady=(0, 4))

        # --- слева: каталог ---
        left = ttk.Frame(paned, padding=(0, 4, 8, 0))
        paned.add(left, weight=1)

        ttk.Label(left, text="Каталог").pack(anchor="w")
        tree_frame = ttk.Frame(left)
        tree_frame.pack(fill="both", expand=True, pady=(4, 6))

        self.tree = ttk.Treeview(tree_frame, show="tree", selectmode="browse")
        scroll = ttk.Scrollbar(tree_frame, orient="vertical",
                               command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll.set)
        self.tree.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")
        self.tree.bind("<<TreeviewSelect>>", self._on_tree_select)

        btns = ttk.Frame(left)
        btns.pack(fill="x", pady=(0, 6))
        ttk.Button(btns, text="Добавить фото…",
                   command=self._add_photos).pack(side="left")
        ttk.Button(btns, text="Удалить",
                   command=self._delete_current).pack(side="left", padx=(6, 0))

        # --- справа: форма товара ---
        right = ttk.Frame(paned, padding=(8, 4, 0, 0))
        paned.add(right, weight=3)

        form = ttk.Frame(right)
        form.pack(fill="both", expand=True)
        form.columnconfigure(1, weight=1)
        form.rowconfigure(1, weight=1)

        # Фото-превью (левая колонка)
        ttk.Label(form, text="Фото").grid(row=0, column=0, sticky="nw")
        self.preview = ttk.Label(
            form, text="нет фото", anchor="center", justify="center",
            relief="sunken", width=32,
        )
        self.preview.grid(row=1, column=0, sticky="nsw", padx=(0, 12), pady=(4, 0))
        self.thumb_info = ttk.Label(form, text="", foreground="#555")
        self.thumb_info.grid(row=2, column=0, sticky="w",
                             padx=(0, 12), pady=(2, 0))
        ttk.Button(form, text="Заменить фото…",
                   command=self._replace_photo).grid(row=3, column=0,
                                                     sticky="w", pady=(6, 0),
                                                     padx=(0, 12))

        # Поля (правая колонка)
        fields = ttk.Frame(form)
        fields.grid(row=0, column=1, rowspan=4, sticky="nsew", pady=(0, 0))
        fields.columnconfigure(1, weight=1)
        fields.rowconfigure(3, weight=1)

        ttk.Label(fields, text="Название:").grid(row=0, column=0, sticky="w",
                                                 pady=2)
        self.f_name = ttk.Entry(fields)
        self.f_name.grid(row=0, column=1, sticky="ew", pady=2, padx=(8, 0))

        ttk.Label(fields, text="Описание:").grid(row=1, column=0, sticky="nw",
                                                 pady=2)
        self.f_desc = tk.Text(fields, height=4, wrap="word", undo=True)
        self.f_desc.grid(row=1, column=1, sticky="ew", pady=2, padx=(8, 0))

        row2 = ttk.Frame(fields)
        row2.grid(row=2, column=1, sticky="ew", pady=2, padx=(8, 0))
        row2.columnconfigure(0, weight=1)
        ttk.Label(fields, text="Бейдж:").grid(row=2, column=0, sticky="w",
                                              pady=2)
        self.f_badge = ttk.Entry(row2)
        self.f_badge.grid(row=0, column=0, sticky="ew")
        ttk.Label(row2, text="напр. «Хит», можно пусто",
                  foreground="#777").grid(row=0, column=1, padx=(8, 0))

        cat_row = ttk.Frame(fields)
        cat_row.grid(row=3, column=1, sticky="new", pady=2, padx=(8, 0))
        cat_row.columnconfigure(1, weight=1)
        ttk.Label(fields, text="Категория:").grid(row=3, column=0, sticky="nw",
                                                  pady=2)
        self.f_cat = ttk.Combobox(cat_row, state="readonly")
        self.f_cat.grid(row=0, column=0, sticky="ew")
        self.f_cat.bind("<<ComboboxSelected>>", self._mark_dirty)

        slug_row = ttk.Frame(fields)
        slug_row.grid(row=4, column=1, sticky="ew", pady=2, padx=(8, 0))
        slug_row.columnconfigure(1, weight=1)
        ttk.Label(fields, text="Имя файла:").grid(row=4, column=0, sticky="w",
                                                  pady=2)
        self.f_slug = ttk.Entry(slug_row)
        self.f_slug.grid(row=0, column=0, sticky="ew")
        ttk.Label(slug_row, text=".webp").grid(row=0, column=1, sticky="w",
                                               padx=(2, 0))
        ttk.Button(slug_row, text="Из имени", width=8,
                   command=self._slug_from_name).grid(row=0, column=2,
                                                      padx=(8, 0))

        hint = ttk.Label(
            fields,
            text="Путь на сайте: assets/img/products/<имя файла>.webp",
            foreground="#777",
        )
        hint.grid(row=5, column=0, columnspan=2, sticky="w", pady=(6, 0))

        action_row = ttk.Frame(fields)
        action_row.grid(row=6, column=0, columnspan=2, sticky="ew",
                        pady=(10, 0))
        self.btn_save = ttk.Button(action_row, text="Сохранить",
                                   command=self._save_form)
        self.btn_save.pack(side="left")
        self.btn_delete = ttk.Button(action_row, text="Удалить товар",
                                     command=self._delete_current)
        self.btn_delete.pack(side="left", padx=(6, 0))
        self.dirty_label = ttk.Label(action_row, text="", foreground="#b00")
        self.dirty_label.pack(side="left", padx=(12, 0))
        self.overwrite_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            action_row,
            text="Перезаписывать при совпадении имени файла",
            variable=self.overwrite_var,
        ).pack(side="right")

        # Статус-строка
        self.status = ttk.Label(self, text="Готово", relief="sunken",
                                anchor="w", padding=(6, 2))
        self.status.pack(fill="x", side="bottom")

        # Drag & drop фотографий: ловим на всём окне и на крупных виджетах,
        # иначе дроп поверх дерева/формы может не дойти до корня.
        if _HAS_DND:
            for target in (self, paned, self.tree, self.preview, left, right):
                try:
                    target.drop_target_register(DND_FILES)
                    target.dnd_bind("<<Drop>>", self._on_drop)
                except Exception:
                    pass

        for widget in (self.f_name, self.f_desc, self.f_badge, self.f_slug):
            widget.bind("<KeyRelease>", self._mark_dirty)
            # вставка/вырезание мышью (правый клик) не даёт <KeyRelease>
            widget.bind("<<Paste>>", self._mark_dirty)
            widget.bind("<<Cut>>", self._mark_dirty)
            _attach_edit_menu(widget, is_text=isinstance(widget, tk.Text))

        self._set_form_enabled(False)

    # -- рабочая папка ----------------------------------------------------

    def _init_workspace(self) -> None:
        cfg = _load_app_cfg()
        saved = cfg.get("workspace")
        legacy = Path.home() / "Каталог колбасы"   # старый путь по умолчанию
        target = _app_dir()                        # папка программы (exe/скрипт)
        note = ""

        if saved and Path(saved).exists() and Path(saved) != legacy:
            path = Path(saved)                     # свою папку не трогаем
        else:
            # папка по умолчанию — рядом с программой; данные из старой
            # папки в профиле переносим сюда один раз
            path = target
            if (
                not (target / "catalog.json").exists()
                and (legacy / "catalog.json").exists()
            ):
                status = migrate_legacy_workspace(legacy, target)
                if status == "fail":
                    path = legacy                  # не перенеслось — по-старому
                elif status == "partial":
                    note = ("Рабочая папка — рядом с программой, но часть "
                            "фото не скопировалась; они остались в "
                            f"«{legacy}».")
                elif status == "ok":
                    note = "Данные перенесены в папку программы."
        try:
            self._open_workspace(path, initial=True)
        except Exception as exc:
            messagebox.showerror(
                "Ошибка открытия",
                f"Не удалось открыть рабочую папку:\n{path}\n\n{exc}",
            )
            raise SystemExit(1)
        if note:
            self._set_status(note)

    def _open_workspace(self, path: Path, initial: bool = False) -> bool:
        if not initial and not self._confirm_discard_or_save():
            return False
        self.ws = Workspace(path)
        self.ws.open()
        cfg = _load_app_cfg()
        cfg["workspace"] = str(self.ws.root)
        _save_app_cfg(cfg)

        self.current_key = None
        self.dirty = False
        self._last_cat_id = None
        self.ws_label.configure(text=f"Рабочая папка: {self.ws.root}")
        self._reload_tree()
        self._clear_form()
        self._set_status(f"Открыта рабочая папка: {self.ws.root}")
        return True

    def _ask_workspace(self) -> None:
        if self.ws is None:
            return
        chosen = filedialog.askdirectory(
            title="Выберите рабочую папку",
            initialdir=str(self.ws.root),
        )
        if chosen:
            self._open_workspace(Path(chosen))

    def _reveal_workspace(self) -> None:
        if self.ws:
            _reveal(self.ws.root)

    # -- дерево каталога --------------------------------------------------

    def _reload_tree(self, select: str | None = None) -> None:
        if self.ws is None:
            return
        self.tree.delete(*self.tree.get_children())
        for cat in self.ws.catalog["categories"]:
            cid = cat["id"]
            iid = f"c:{cid}"
            self.tree.insert(
                "", "end", iid=iid, open=True,
                text=f"{cat['title']}  ({len(cat['products'])})",
            )
            for prod in cat["products"]:
                mark = " •" if prod.get("badge") else ""
                self.tree.insert(
                    iid, "end", iid=f"p:{cid}:{prod['slug']}",
                    text=prod["name"] + mark,
                )
        if select and self.tree.exists(select):
            self.tree.selection_set(select)
            self.tree.see(select)

    def _on_tree_select(self, _event=None) -> None:
        if self._loading or self.ws is None:
            return
        if self._suppress_select_once:
            self._suppress_select_once = False
            return
        sel = self.tree.selection()
        if not sel:
            return
        iid = sel[0]
        if iid.startswith("p:"):
            _, cat_id, slug = iid.split(":", 2)
            if self.current_key == (cat_id, slug) and not self.dirty:
                return
            if not self._confirm_discard_or_save():
                self._restore_selection()
                return
            self._select_iid(iid)
            self._load_product(cat_id, slug)
        elif iid.startswith("c:"):
            if not self._confirm_discard_or_save():
                self._restore_selection()
                return
            self._select_iid(iid)
            cat_id = iid[2:]
            cat = self.ws.find_category(cat_id)
            if cat:
                self.current_key = None
                self.dirty = False
                self._clear_form()
                self.preview.configure(
                    image="", text=f"{cat['title']}\n\n{cat['description']}"
                )
                self._set_status(
                    f"Категория: {cat['title']} — товаров: {len(cat['products'])}"
                )

    def _select_iid(self, iid: str) -> None:
        """Поставить выделение, не порождая лишних <<TreeviewSelect>>."""
        if self.tree.selection() == (iid,):
            return
        self._loading = True
        try:
            self.tree.selection_set(iid)
            self.tree.see(iid)
        finally:
            self._loading = False
        # событие может прийти и асинхронно — гасим следующее
        self._suppress_select_once = True

    def _restore_selection(self) -> None:
        """Вернуть выделение на текущий товар после отмены переключения."""
        if self.current_key:
            back = f"p:{self.current_key[0]}:{self.current_key[1]}"
            if self.tree.exists(back) and self.tree.selection() != (back,):
                self._suppress_select_once = True
                self.tree.selection_set(back)

    # -- форма ------------------------------------------------------------

    def _set_form_enabled(self, enabled: bool) -> None:
        state = "normal" if enabled else "disabled"
        for entry in (self.f_name, self.f_badge, self.f_slug):
            entry.configure(state=state)
        self.f_desc.configure(state=state)
        self.f_cat.configure(state="readonly" if enabled else "disabled")
        for btn in (self.btn_save, self.btn_delete):
            btn.configure(state=state)

    def _clear_form(self) -> None:
        self._loading = True
        try:
            # поля могут быть заблокированы — временно разблокируем для очистки
            for entry in (self.f_name, self.f_badge, self.f_slug):
                entry.configure(state="normal")
            self.f_desc.configure(state="normal")
            self.f_cat.configure(state="readonly")

            self.f_name.delete(0, "end")
            self.f_desc.delete("1.0", "end")
            self.f_badge.delete(0, "end")
            self.f_slug.delete(0, "end")
            self.f_cat.set("")
            self.preview.configure(image="", text="нет фото")
            self._thumb_ref = None
            self.thumb_info.configure(text="")
            self.dirty_label.configure(text="")
        finally:
            self._loading = False
            # форма активна, только если открыт какой-то товар
            self._set_form_enabled(self.current_key is not None)

    def _update_cat_combo(self, selected_id: str | None = None) -> None:
        cats = self.ws.catalog["categories"] if self.ws else []
        self._cat_ids = [c["id"] for c in cats]
        self.f_cat.configure(values=[c["title"] for c in cats])
        if selected_id in self._cat_ids:
            self.f_cat.current(self._cat_ids.index(selected_id))

    def _load_product(self, cat_id: str, slug: str) -> None:
        if self.ws is None:
            return
        found = self.ws.find_product(cat_id, slug)
        if found is None:
            self._reload_tree()
            return
        _cat, prod = found
        self._loading = True
        try:
            self._set_form_enabled(True)
            self._update_cat_combo(cat_id)
            self.f_name.delete(0, "end")
            self.f_name.insert(0, prod["name"])
            self.f_desc.delete("1.0", "end")
            self.f_desc.insert("1.0", prod.get("description", ""))
            self.f_badge.delete(0, "end")
            if prod.get("badge"):
                self.f_badge.insert(0, prod["badge"])
            self.f_slug.delete(0, "end")
            self.f_slug.insert(0, prod["slug"])
            self.dirty_label.configure(text="")
        finally:
            self._loading = False
        self.current_key = (cat_id, slug)
        self.dirty = False
        self._last_cat_id = cat_id
        self._show_thumb(self.ws.image_path(slug))
        self._set_status(f"Товар: {prod['name']}")

    def _show_thumb(self, path: Path | None, note: str = "") -> None:
        try:
            if path and path.exists():
                with Image.open(path) as im:
                    w, h = im.size
                    if im.mode not in ("RGB", "RGBA"):
                        im = im.convert("RGBA")
                    im.thumbnail((260, 200))
                    self._thumb_ref = ImageTk.PhotoImage(im)
                self.preview.configure(image=self._thumb_ref, text="")
                self.thumb_info.configure(
                    text=f"{w}×{h} · {format_file_size(path.stat().st_size)}")
                return
        except Exception:
            pass
        self._thumb_ref = None
        self.preview.configure(image="", text=note or "фото не найдено\nв рабочей папке")
        self.thumb_info.configure(text="")

    def _mark_dirty(self, _event=None) -> None:
        if self._loading or self.current_key is None:
            return
        if not self.dirty:
            self.dirty = True
            self.dirty_label.configure(text="• не сохранено")

    def _slug_from_name(self) -> None:
        slug = translit_slug(self.f_name.get())
        if slug:
            self.f_slug.delete(0, "end")
            self.f_slug.insert(0, slug)
            self._mark_dirty()

    def _save_form(self) -> bool:
        if self.ws is None or self.current_key is None:
            return True
        name = self.f_name.get().strip()
        description = self.f_desc.get("1.0", "end").strip()
        badge = self.f_badge.get().strip()
        slug = self.f_slug.get().strip().lower()
        cat_index = self.f_cat.current()
        if cat_index < 0 or cat_index >= len(getattr(self, "_cat_ids", [])):
            messagebox.showerror("Ошибка", "Выберите категорию.")
            return False
        cat_id = self._cat_ids[cat_index]

        replaced = self.ws.slug_taken(slug, exclude=self.current_key)
        overwrite = bool(self.overwrite_var.get()) and replaced

        try:
            self.ws.update_product(
                *self.current_key,
                name=name, description=description,
                badge=badge or None,
                new_slug=slug, new_cat_id=cat_id,
                overwrite=overwrite,
            )
        except ValueError as exc:
            messagebox.showerror("Ошибка сохранения", str(exc))
            return False

        self.dirty = False
        self.overwrite_var.set(False)
        self.dirty_label.configure(text="")
        new_iid = f"p:{cat_id}:{slug}"
        self._reload_tree(select=new_iid)
        self.current_key = (cat_id, slug)
        if replaced and overwrite:
            self._set_status(f"Перезаписан существующий товар: {name}")
        else:
            self._set_status(f"Сохранено: {name}")
        return True

    def _confirm_discard_or_save(self) -> bool:
        """True — можно продолжать; False — отмена."""
        if not self.dirty or self.current_key is None:
            return True
        answer = messagebox.askyesnocancel(
            "Несохранённые изменения",
            "Сохранить изменения текущего товара?",
        )
        if answer is None:
            return False
        if answer:
            return self._save_form()
        # «Нет» — отменить правки
        if self.current_key:
            self._load_product(*self.current_key)
        self.dirty = False
        return True

    # -- добавление фото --------------------------------------------------

    def _add_photos(self) -> None:
        if self.ws is None:
            return
        if not self._confirm_discard_or_save():
            return
        kwargs = {}
        start = _recall_dir("last_open_dir")
        if start:
            kwargs["initialdir"] = start
        paths = filedialog.askopenfilenames(
            title="Выберите фото товара", filetypes=IMAGE_FILETYPES, **kwargs,
        )
        if paths:
            _remember_dir("last_open_dir", str(Path(paths[0]).parent))
        for raw in paths:
            if not self._add_one_photo(Path(raw)):
                break

    def _add_one_photo(self, src: Path) -> bool:
        """Окно ввода данных для одного фото. False — пользователь отменил."""
        dialog = AddProductDialog(self, src, self._last_cat_id)
        self.wait_window(dialog)
        if not dialog.success:
            return False
        self._last_cat_id = dialog.category_id
        self._reload_tree(select=f"p:{dialog.category_id}:{dialog.slug}")
        # статус через таймер: событие выбора в дереве успеет отработать первым
        if dialog.overwritten:
            msg = f"Перезаписан существующий товар: {dialog.product_name}"
        else:
            msg = f"Добавлен товар: {dialog.product_name}"
        self.after(80, lambda: self._set_status(msg))
        return True

    def _on_drop(self, event) -> None:
        if self.ws is None:
            return
        try:
            files = list(self.tk.splitlist(event.data))
        except Exception:
            files = [event.data]
        images = [
            f for f in files if Path(f).suffix.lower() in IMAGE_EXTS
        ]
        if not images:
            self._set_status("Перетащите файлы-изображения (jpg, png, webp…)")
            return
        # Пачка из нескольких файлов: можно заменить фото существующих
        # товаров (с предпросмотром) — или добавить новые, как раньше.
        batch = False
        if len(images) > 1:
            batch = messagebox.askyesno(
                "Пачка фото",
                f"Перетащено файлов: {len(images)}.\n\n"
                "Да — заменить фото существующих товаров (с предпросмотром).\n"
                "Нет — добавить как новые товары, как обычно.",
                parent=self,
            )
        if not self._confirm_discard_or_save():
            return
        if batch:
            self._batch_replace_files([Path(f) for f in images])
            return
        for raw in images:
            if not self._add_one_photo(Path(raw)):
                break

    def _replace_photo(self) -> None:
        if self.ws is None or self.current_key is None:
            return
        cat_id, slug = self.current_key
        if not self._save_form():
            return
        kwargs = {}
        start = _recall_dir("last_open_dir")
        if start:
            kwargs["initialdir"] = start
        paths = filedialog.askopenfilenames(
            title="Выберите новое фото", filetypes=IMAGE_FILETYPES, **kwargs,
        )
        if not paths:
            return
        _remember_dir("last_open_dir", str(Path(paths[0]).parent))
        try:
            self.ws.convert_image(paths[0], slug)
        except Exception as exc:
            messagebox.showerror("Ошибка", f"Не удалось обработать фото:\n{exc}")
            return
        self._show_thumb(self.ws.image_path(slug))
        self._set_status(f"Фото заменено: {slug}.webp")

    # -- пакетная замена фото ---------------------------------------------

    def _batch_replace(self) -> None:
        """Папка с исходниками → предпросмотр сопоставлений → замена."""
        if self.ws is None:
            return
        if not self._products():
            self._set_status("Сначала добавьте товары — заменять пока нечего.")
            return
        kwargs = {}
        start = _recall_dir("last_open_dir")
        if start:
            kwargs["initialdir"] = start
        folder = filedialog.askdirectory(title="Папка с исходными фото", **kwargs)
        if not folder:
            return
        _remember_dir("last_open_dir", folder)
        files = sorted(
            p for p in Path(folder).iterdir()
            if p.is_file() and p.suffix.lower() in IMAGE_EXTS
        )
        if not files:
            messagebox.showinfo(
                "Пусто", "В папке нет файлов-изображений.", parent=self)
            return
        self._batch_replace_files(files)

    def _batch_replace_files(self, files: list) -> None:
        if self.ws is None:
            return
        if not self._products():
            self._set_status("Заменять нечего — в каталоге нет товаров.")
            return
        BatchReplaceDialog(self, [Path(f) for f in files])

    def _products(self) -> list:
        if self.ws is None:
            return []
        out: list = []
        for cat in self.ws.catalog.get("categories", []):
            out.extend(cat.get("products", []))
        return out

    def _batch_done(self, replaced: list, stats: str) -> None:
        """После применения: обновить дерево, превью и статус."""
        sel = None
        if self.current_key:
            sel = f"p:{self.current_key[0]}:{self.current_key[1]}"
        self._reload_tree(select=sel)
        if (self.ws and self.current_key
                and self.current_key[1] in replaced):
            self._show_thumb(self.ws.image_path(self.current_key[1]))
        self._set_status(stats)

    def _delete_current(self) -> None:
        if self.ws is None or self.current_key is None:
            return
        cat_id, slug = self.current_key
        found = self.ws.find_product(cat_id, slug)
        if found is None:
            return
        _cat, prod = found
        if not messagebox.askyesno(
            "Удаление",
            f"Удалить товар «{prod['name']}»?\n\n"
            f"Файл {slug}.webp тоже будет удалён из рабочей папки.",
        ):
            return
        try:
            self.ws.delete_product(cat_id, slug)
        except ValueError as exc:
            messagebox.showerror("Ошибка", str(exc))
            return
        self.current_key = None
        self.dirty = False
        self._clear_form()
        self._set_form_enabled(False)
        self._reload_tree()
        self._set_status(f"Удалено: {prod['name']}")

    # -- экспорт ----------------------------------------------------------

    def _export(self) -> None:
        if self.ws is None:
            return
        if not self._confirm_discard_or_save():
            return
        # подстраховка: содержимое формы в каталог перед экспортом,
        # даже если отметка «не сохранено» по какой-то причине не сработала
        if not self._save_form():
            return
        ExportDialog(self)

    def _run_export(self, dest: Path, square: int | None) -> None:
        """Собственно экспорт (из окна экспорта): папка + квадрат."""
        if self.ws is None:
            return
        _remember_dir("last_export_dir", str(dest))
        self.configure(cursor="watch")
        self.update_idletasks()
        try:
            report = self.ws.export(dest, square=square)
        except Exception as exc:
            messagebox.showerror("Ошибка экспорта", str(exc))
            return
        finally:
            self.configure(cursor="")

        lines = [
            f"Готово: {report['js_path']}",
            "",
            f"Товаров в каталоге: {report['total']}",
            f"Скопировано фото: {len(report['copied'])}",
        ]
        if report.get("square"):
            lines.append(
                f"Пережато в квадрат: {report['square']}×{report['square']}")
        if report["missing"]:
            lines += [
                "",
                "Нет файла в рабочей папке (путь в products.js записан, "
                "файл не скопирован):",
                *("  • " + s for s in report["missing"][:12]),
            ]
            if len(report["missing"]) > 12:
                lines.append(f"  … и ещё {len(report['missing']) - 12}")
        lines += [
            "",
            "Перенесите в сайт вручную:",
            "  • products.js → папка сайта с JS;",
            "  • assets/img/products → папка ассетов сайта.",
        ]
        messagebox.showinfo("Экспорт завершён", "\n".join(lines))
        sq = report.get("square")
        self._set_status(
            f"Экспорт: {report['js_path']}"
            + (f" (квадрат {sq}×{sq})" if sq else ""))

    # -- проверка грамматики ---------------------------------------------

    def _grammar_check(self) -> None:
        if self.ws is None or getattr(self, "_gc_running", False):
            return
        if not self._confirm_discard_or_save():
            return

        # собираем все тексты: категории (название/короткое/описание)
        # и товары (название/описание)
        segments: list[dict] = []
        for cat in self.ws.catalog["categories"]:
            for field, label in (("title", "название"),
                                 ("short", "короткое название"),
                                 ("description", "описание")):
                text = (cat.get(field) or "").strip()
                if text:
                    segments.append({
                        "kind": "category", "cat_id": cat["id"],
                        "field": field,
                        "where": f"Категория «{cat['title']}» — {label}",
                        "text": text,
                    })
            for prod in cat["products"]:
                for field, label in (("name", "название"),
                                     ("description", "описание")):
                    text = (prod.get(field) or "").strip()
                    if text:
                        segments.append({
                            "kind": "product", "cat_id": cat["id"],
                            "slug": prod["slug"], "field": field,
                            "where": f"«{prod['name']}» — {label}",
                            "text": text,
                        })
        if not segments:
            messagebox.showinfo("Грамматика", "Нет текстов для проверки.",
                                parent=self)
            return

        self._gc_running = True
        self._gc_ws = self.ws
        self._gc_progress = (0, len(segments))
        self._gc_result: tuple | None = None
        texts = [s["text"] for s in segments]
        self.configure(cursor="watch")
        self._set_status("Проверка грамматики: подготовка…")

        def worker() -> None:
            try:
                res = check_texts(
                    texts,
                    progress=lambda d, t: setattr(
                        self, "_gc_progress", (d, t)),
                )
                self._gc_result = ("ok", res)
            except GrammarError as exc:
                self._gc_result = ("err", str(exc))
            except Exception as exc:            # неожиданное — не роняем всё
                self._gc_result = ("err", f"Ошибка проверки: {exc}")

        threading.Thread(target=worker, daemon=True).start()
        self.after(150, self._poll_grammar, segments)

    def _poll_grammar(self, segments: list) -> None:
        if self._gc_result is None:
            done, total = self._gc_progress
            if total:
                pct = int(done * 100 / total)
                self._set_status(
                    f"Проверка грамматики… {pct}% ({done}/{total})")
            self.after(200, self._poll_grammar, segments)
            return
        self.configure(cursor="")
        self._gc_running = False
        kind, payload = self._gc_result
        self._gc_result = None
        if kind == "err":
            self._set_status("Проверка грамматики не выполнена")
            messagebox.showerror("Грамматика", payload, parent=self)
            return
        if self._gc_ws is not self.ws:
            self._set_status("Проверка отменена: рабочая папка изменилась")
            return
        results = payload
        n = sum(len(r) for r in results)
        if n == 0:
            self._set_status("Грамматика: ошибок не найдено")
            messagebox.showinfo("Грамматика", "Ошибок не найдено.",
                                parent=self)
            return
        self._set_status(f"Грамматика: найдено ошибок — {n}")
        GrammarResultsDialog(self, segments, results)

    def _apply_grammar_fixes(self, segments: list, new_texts: list) -> int:
        """Пишет исправленные тексты в каталог. Возвращает число изменений."""
        if self.ws is None:
            return 0
        changed = 0
        for i, seg in enumerate(segments):
            new = new_texts[i]
            if new == seg["text"]:
                continue
            changed += 1
            if seg["kind"] == "product":
                found = self.ws.find_product(seg["cat_id"], seg["slug"])
                if found:
                    found[1][seg["field"]] = new
            else:
                cat = self.ws.find_category(seg["cat_id"])
                if cat:
                    cat[seg["field"]] = new
        if changed:
            self.ws.save_catalog()
            self._reload_tree()
            if self.current_key:
                self._load_product(*self.current_key)
            self._set_status(f"Грамматика: исправлено текстов — {changed}")
        return changed

    # -- диалоги ----------------------------------------------------------

    def _settings_dialog(self) -> None:
        if self.ws is None:
            return
        SettingsDialog(self, self.ws)

    def _categories_dialog(self) -> None:
        if self.ws is None:
            return
        CategoriesDialog(self, self.ws, on_save=self._reload_tree)

    def _about(self) -> None:
        dnd_note = (
            "Drag & drop включён (tkinterdnd2)." if _HAS_DND
            else "Drag & drop выключен — установите tkinterdnd2."
        )
        messagebox.showinfo(
            "О программе",
            "Редактор каталога «Канская колбаса»\n\n"
            "Автономный редактор: фото → webp + products.js.\n"
            "Данные хранятся в рабочей папке (catalog.json, products/),\n"
            "экспорт — отдельной папкой, перенос на сайт вручную.\n\n"
            f"{dnd_note}",
        )

    # -- утилиты ----------------------------------------------------------

    def _set_status(self, text: str) -> None:
        self.status.configure(text=text)

    def _on_quit(self) -> None:
        if not self._confirm_discard_or_save():
            return
        self.destroy()


# ===========================================================================
# Диалог добавления товара
# ===========================================================================

class AddProductDialog(tk.Toplevel):
    def __init__(self, app: EditorApp, src: Path, default_cat_id: str | None):
        super().__init__(app)
        self.app = app
        self.src = src
        self.success = False
        self.category_id: str | None = None
        self.slug: str | None = None

        self.title(f"Новый товар — {src.name}")
        self.transient(app)
        self.grab_set()
        self.resizable(False, False)
        self.overwritten = False
        self.product_name = ""

        body = ttk.Frame(self, padding=14)
        body.pack(fill="both", expand=True)

        # превью
        ttk.Label(body, text="Фото").grid(row=0, column=0, sticky="nw")
        self.preview = ttk.Label(body, text="", relief="sunken", width=30,
                                 anchor="center")
        self.preview.grid(row=1, column=0, rowspan=6, sticky="n",
                          padx=(0, 14))
        self.thumb_info = ttk.Label(body, text="", foreground="#555")
        self.thumb_info.grid(row=7, column=0, sticky="w", padx=(0, 14))
        self._show_thumb(src)

        fields = ttk.Frame(body)
        fields.grid(row=0, column=1, sticky="nsew")
        fields.columnconfigure(1, weight=1)

        ttk.Label(fields, text="Название:").grid(row=0, column=0, sticky="w",
                                                 pady=2)
        self.f_name = ttk.Entry(fields, width=42)
        self.f_name.grid(row=0, column=1, sticky="ew", pady=2, padx=(8, 0))
        self.f_name.insert(0, src.stem)

        ttk.Label(fields, text="Категория:").grid(row=1, column=0, sticky="w",
                                                  pady=2)
        self.f_cat = ttk.Combobox(fields, state="readonly", width=39)
        self.f_cat.grid(row=1, column=1, sticky="ew", pady=2, padx=(8, 0))
        cats = app.ws.catalog["categories"] if app.ws else []
        self._cat_ids = [c["id"] for c in cats]
        self.f_cat.configure(values=[c["title"] for c in cats])
        want = default_cat_id if default_cat_id in self._cat_ids else (
            self._cat_ids[0] if self._cat_ids else None
        )
        if want:
            self.f_cat.current(self._cat_ids.index(want))

        ttk.Label(fields, text="Описание:").grid(row=2, column=0, sticky="nw",
                                                 pady=2)
        self.f_desc = tk.Text(fields, height=4, width=42, wrap="word")
        self.f_desc.grid(row=2, column=1, sticky="ew", pady=2, padx=(8, 0))

        ttk.Label(fields, text="Бейдж:").grid(row=3, column=0, sticky="w",
                                              pady=2)
        badge_row = ttk.Frame(fields)
        badge_row.grid(row=3, column=1, sticky="ew", pady=2, padx=(8, 0))
        badge_row.columnconfigure(0, weight=1)
        self.f_badge = ttk.Entry(badge_row)
        self.f_badge.grid(row=0, column=0, sticky="ew")
        ttk.Label(badge_row, text="напр. «Хит», можно пусто",
                  foreground="#777").grid(row=0, column=1, padx=(8, 0))

        ttk.Label(fields, text="Имя файла:").grid(row=4, column=0, sticky="w",
                                                  pady=2)
        slug_row = ttk.Frame(fields)
        slug_row.grid(row=4, column=1, sticky="ew", pady=2, padx=(8, 0))
        slug_row.columnconfigure(1, weight=1)
        self.f_slug = ttk.Entry(slug_row)
        self.f_slug.grid(row=0, column=0, sticky="ew")
        ttk.Label(slug_row, text=".webp").grid(row=0, column=1, sticky="w",
                                               padx=(2, 0))
        ttk.Button(slug_row, text="Из имени", width=8,
                   command=self._slug_from_name).grid(row=0, column=2,
                                                      padx=(8, 0))
        suggested = translit_slug(src.stem)
        if suggested:
            self.f_slug.insert(0, suggested)

        self.overwrite = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            fields,
            text="Перезаписывать существующий товар и фото, если имя файла занято",
            variable=self.overwrite,
        ).grid(row=5, column=0, columnspan=2, sticky="w", pady=(6, 0))

        self.error = ttk.Label(fields, text="", foreground="#b00")
        self.error.grid(row=6, column=0, columnspan=2, sticky="w", pady=(6, 0))

        btns = ttk.Frame(fields)
        btns.grid(row=7, column=0, columnspan=2, sticky="e", pady=(10, 0))
        ttk.Button(btns, text="Отмена",
                   command=self._cancel).pack(side="right")
        ttk.Button(btns, text="Добавить",
                   command=self._ok).pack(side="right", padx=(0, 8))

        # Enter подтверждает в текстовых полях (не в «Описание» — там перенос)
        self.f_name.bind("<Return>", lambda _e: self._ok())
        self.f_slug.bind("<Return>", lambda _e: self._ok())
        for w in (self.f_name, self.f_badge, self.f_slug, self.f_desc):
            _attach_edit_menu(w, is_text=isinstance(w, tk.Text))
        self.bind("<Escape>", lambda _e: self._cancel())
        self.protocol("WM_DELETE_WINDOW", self._cancel)

        # центрируем над родителем
        self.update_idletasks()
        x = app.winfo_rootx() + (app.winfo_width() - self.winfo_width()) // 2
        y = app.winfo_rooty() + (app.winfo_height() - self.winfo_height()) // 2
        self.geometry(f"+{max(0, x)}+{max(0, y)}")
        self.f_name.focus_set()
        self.f_name.select_range(0, "end")

    def _cancel(self) -> None:
        self.success = False
        self.destroy()

    def _show_thumb(self, path: Path) -> None:
        try:
            with Image.open(path) as im:
                w, h = im.size
                if im.mode not in ("RGB", "RGBA"):
                    im = im.convert("RGBA")
                im.thumbnail((240, 180))
                self._ref = ImageTk.PhotoImage(im)
            self.preview.configure(image=self._ref, text="")
            self.thumb_info.configure(
                text=f"{w}×{h} · {format_file_size(path.stat().st_size)}")
        except Exception:
            self.preview.configure(text="нет\nпревью")
            self.thumb_info.configure(text="")

    def _slug_from_name(self) -> None:
        slug = translit_slug(self.f_name.get())
        if slug:
            self.f_slug.delete(0, "end")
            self.f_slug.insert(0, slug)

    def _ok(self) -> None:
        app = self.app
        if app.ws is None:
            return
        name = self.f_name.get().strip()
        description = self.f_desc.get("1.0", "end").strip()
        badge = self.f_badge.get().strip()
        slug = self.f_slug.get().strip().lower()
        cat_index = self.f_cat.current()
        if cat_index < 0 or cat_index >= len(self._cat_ids):
            self.error.configure(text="Выберите категорию.")
            return
        if not name:
            self.error.configure(text="Введите название товара.")
            return
        if not description:
            self.error.configure(text="Введите описание товара.")
            return
        if not SLUG_RE.match(slug):
            self.error.configure(
                text="Имя файла: строчные латинские буквы, цифры, дефисы."
            )
            return

        exists = app.ws.slug_taken(slug)
        overwrite = self.overwrite.get()

        self.error.configure(text="")
        self.configure(cursor="watch")
        self.update_idletasks()
        try:
            app.ws.add_product(
                self._cat_ids[cat_index],
                name=name, description=description,
                slug=slug, badge=badge or None,
                src_image=self.src,
                overwrite=overwrite,
            )
        except ValueError as exc:
            self.configure(cursor="")
            self.error.configure(text=str(exc))
            return
        except Exception as exc:
            self.configure(cursor="")
            self.error.configure(text=f"Ошибка обработки фото: {exc}")
            return
        self.configure(cursor="")

        self.category_id = self._cat_ids[cat_index]
        self.slug = slug
        self.overwritten = exists and overwrite
        self.product_name = name
        self.success = True
        self.destroy()


# ===========================================================================
# Диалог настроек изображений
# ===========================================================================

class SettingsDialog(tk.Toplevel):
    def __init__(self, app: EditorApp, ws: Workspace):
        super().__init__(app)
        self.ws = ws
        self.title("Настройки изображений")
        self.transient(app)
        self.grab_set()
        self.resizable(False, False)

        body = ttk.Frame(self, padding=16)
        body.pack(fill="both", expand=True)

        ttk.Label(body, text="Максимальная ширина, px:").grid(
            row=0, column=0, sticky="w", pady=4)
        self.f_width = ttk.Spinbox(body, from_=400, to=4000, increment=100,
                                   width=10)
        self.f_width.grid(row=0, column=1, sticky="w", padx=(10, 0), pady=4)
        self.f_width.delete(0, "end")
        self.f_width.insert(0, str(ws.settings.get("max_width", 1200)))

        ttk.Label(body, text="Качество webp (10–100):").grid(
            row=1, column=0, sticky="w", pady=4)
        self.f_quality = ttk.Spinbox(body, from_=10, to=100, increment=5,
                                     width=10)
        self.f_quality.grid(row=1, column=1, sticky="w", padx=(10, 0), pady=4)
        self.f_quality.delete(0, "end")
        self.f_quality.insert(0, str(ws.settings.get("quality", 80)))

        ttk.Label(
            body,
            text="Применяется к новым фото при добавлении и замене.",
            foreground="#777",
        ).grid(row=2, column=0, columnspan=2, sticky="w", pady=(8, 0))

        _attach_edit_menu(self.f_width)
        _attach_edit_menu(self.f_quality)

        btns = ttk.Frame(body)
        btns.grid(row=3, column=0, columnspan=2, sticky="e", pady=(14, 0))
        ttk.Button(btns, text="Отмена", command=self.destroy).pack(side="right")
        ttk.Button(btns, text="Сохранить",
                   command=self._save).pack(side="right", padx=(0, 8))
        self.bind("<Escape>", lambda _e: self.destroy())

    def _save(self) -> None:
        try:
            width = int(self.f_width.get())
            quality = int(self.f_quality.get())
            if not (400 <= width <= 4000):
                raise ValueError
            if not (10 <= quality <= 100):
                raise ValueError
        except ValueError:
            messagebox.showerror(
                "Ошибка",
                "Ширина: 400–4000, качество: 10–100.",
                parent=self,
            )
            return
        self.ws.save_settings({"max_width": width, "quality": quality})
        self.destroy()


# ===========================================================================
# Диалог категорий
# ===========================================================================

class CategoriesDialog(tk.Toplevel):
    """Добавление, редактирование и удаление категорий каталога."""

    def __init__(self, app: EditorApp, ws: Workspace, on_save=None):
        super().__init__(app)
        self.ws = ws
        self.on_save = on_save
        self.title("Категории каталога")
        self.transient(app)
        self.grab_set()
        self.resizable(False, False)
        self._mode = "edit"                 # "edit" | "new"
        self._edit_id: str | None = None

        body = ttk.Frame(self, padding=16)
        body.pack(fill="both", expand=True)
        body.columnconfigure(1, weight=1)

        # строка: выбор категории + кнопки «Добавить» / «Удалить»
        pick_row = ttk.Frame(body)
        pick_row.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 6))
        pick_row.columnconfigure(1, weight=1)
        ttk.Label(pick_row, text="Категория:").grid(row=0, column=0, sticky="w")
        self.f_pick = ttk.Combobox(pick_row, state="readonly")
        self.f_pick.grid(row=0, column=1, sticky="ew", padx=(10, 8))
        ttk.Button(pick_row, text="Добавить",
                   command=self._start_new).grid(row=0, column=2, padx=(0, 4))
        ttk.Button(pick_row, text="Удалить",
                   command=self._delete).grid(row=0, column=3)
        self.f_pick.bind("<<ComboboxSelected>>", self._on_pick)

        ttk.Label(body, text="Название:").grid(row=1, column=0, sticky="w",
                                               pady=4)
        self.f_title = ttk.Entry(body, width=46)
        self.f_title.grid(row=1, column=1, sticky="ew", padx=(10, 0), pady=4)

        ttk.Label(body, text="Короткое:").grid(row=2, column=0, sticky="w",
                                               pady=4)
        self.f_short = ttk.Entry(body, width=46)
        self.f_short.grid(row=2, column=1, sticky="ew", padx=(10, 0), pady=4)

        ttk.Label(body, text="Иконка:").grid(row=3, column=0, sticky="w",
                                             pady=4)
        self.f_icon = ttk.Entry(body, width=46)
        self.f_icon.grid(row=3, column=1, sticky="ew", padx=(10, 0), pady=4)
        ttk.Label(body, text="путь на сайте, напр. assets/img/icon-deli.webp "
                             "(пусто — не менять)",
                  foreground="#777").grid(row=4, column=1, sticky="w",
                                          padx=(10, 0), pady=(0, 4))

        ttk.Label(body, text="Описание:").grid(row=5, column=0, sticky="nw",
                                               pady=4)
        self.f_desc = tk.Text(body, width=46, height=4, wrap="word")
        self.f_desc.grid(row=5, column=1, sticky="ew", padx=(10, 0), pady=4)

        self.error = ttk.Label(body, text="", foreground="#b00")
        self.error.grid(row=6, column=0, columnspan=2, sticky="w",
                        pady=(6, 0))

        btns = ttk.Frame(body)
        btns.grid(row=7, column=0, columnspan=2, sticky="e", pady=(14, 0))
        ttk.Button(btns, text="Закрыть", command=self.destroy).pack(side="right")
        ttk.Button(btns, text="Сохранить",
                   command=self._save).pack(side="right", padx=(0, 8))

        for w in (self.f_title, self.f_short, self.f_icon, self.f_desc):
            _attach_edit_menu(w, is_text=isinstance(w, tk.Text))

        self._reload_pick()
        self._load()

    # -- список в комбобоксе ---------------------------------------------

    def _reload_pick(self, select_id: str | None = None) -> None:
        cats = self.ws.catalog["categories"]
        self._cat_ids = [c["id"] for c in cats]
        titles = [c["title"] for c in cats]
        if self._mode == "new":
            self.f_pick.configure(values=["— Новая категория —"] + titles)
            self.f_pick.current(0)
            return
        self.f_pick.configure(values=titles)
        if select_id is None:
            select_id = self._edit_id
        if select_id in self._cat_ids:
            self.f_pick.current(self._cat_ids.index(select_id))
        elif self._cat_ids:
            self.f_pick.current(0)
            self._edit_id = self._cat_ids[0]
        else:
            self.f_pick.set("")
            self._edit_id = None

    def _on_pick(self, _event=None) -> None:
        idx = self.f_pick.current()
        if self._mode == "new":
            if idx <= 0:
                return                      # заглушка «— Новая категория —»
            # пользователь выбрал существующую — выходим из режима «новая»
            self._mode = "edit"
            self._edit_id = self._cat_ids[idx - 1]
            self._reload_pick(select_id=self._edit_id)
        else:
            if 0 <= idx < len(self._cat_ids):
                self._edit_id = self._cat_ids[idx]
        self.error.configure(text="")
        self._load()

    def _current_id(self) -> str | None:
        return self._edit_id

    # -- режимы ----------------------------------------------------------

    def _start_new(self) -> None:
        self._mode = "new"
        self._edit_id = None
        self._reload_pick()
        for entry in (self.f_title, self.f_short, self.f_icon):
            entry.delete(0, "end")
        self.f_desc.delete("1.0", "end")
        self.error.configure(text="")
        self.f_title.focus_set()

    def _load(self) -> None:
        if self._mode != "edit" or not self._edit_id:
            return
        cat = self.ws.find_category(self._edit_id)
        if not cat:
            return
        for entry in (self.f_title, self.f_short, self.f_icon):
            entry.delete(0, "end")
        self.f_title.insert(0, cat["title"])
        self.f_short.insert(0, cat["short"])
        self.f_icon.insert(0, cat.get("icon", ""))
        self.f_desc.delete("1.0", "end")
        self.f_desc.insert("1.0", cat.get("description", ""))

    def _save(self) -> None:
        title = self.f_title.get().strip()
        short = self.f_short.get().strip()
        icon = self.f_icon.get().strip()
        description = self.f_desc.get("1.0", "end").strip()
        if not title or not short:
            self.error.configure(text="Название и короткое название обязательны.")
            return
        try:
            if self._mode == "new":
                cat = self.ws.add_category(
                    title=title, short=short,
                    description=description, icon=icon or None,
                )
                self._mode = "edit"
                self._edit_id = cat["id"]
                msg = f"Добавлена категория: {cat['title']}"
            else:
                if not self._edit_id:
                    return
                self.ws.update_category(
                    self._edit_id,
                    title=title, short=short,
                    description=description, icon=icon or None,
                )
                cat = self.ws.find_category(self._edit_id)
                msg = f"Категория сохранена: {cat['title']}"
        except ValueError as exc:
            self.error.configure(text=str(exc))
            return
        self.error.configure(text="")
        self._reload_pick(select_id=self._edit_id)
        self._load()
        if self.on_save:
            self.on_save()
        self._set_status(msg)

    def _delete(self) -> None:
        if self._mode == "new":
            # «Удалить» в режиме новой категории = отмена
            self._mode = "edit"
            self._edit_id = None
            self._reload_pick()
            self._load()
            return
        if not self._edit_id:
            return
        cat = self.ws.find_category(self._edit_id)
        if not cat:
            return
        if len(self.ws.catalog["categories"]) <= 1:
            self.error.configure(text="Нельзя удалить последнюю категорию.")
            return
        if cat["products"]:
            # непустая — пусть пользователь выбирает: перенести или удалить вместе
            CategoryDeleteDialog(self, cat)
            return
        if not messagebox.askyesno(
            "Удаление категории",
            f"Удалить пустую категорию «{cat['title']}»?",
            parent=self,
        ):
            return
        try:
            self.ws.delete_category(self._edit_id)
        except ValueError as exc:
            self.error.configure(text=str(exc))
            return
        self._after_category_deleted(f"Категория удалена: {cat['title']}")

    def _after_category_deleted(self, msg: str) -> None:
        """Вызывается дочерним диалогом после удаления категории."""
        self._edit_id = None
        self._reload_pick()
        self._load()
        if self.on_save:
            self.on_save()
        self._set_status(msg)

    def _set_status(self, text: str) -> None:
        if isinstance(self.master, EditorApp):
            self.master._set_status(text)


# ===========================================================================
# Диалог: что делать с товарами при удалении непустой категории
# ===========================================================================

class CategoryDeleteDialog(tk.Toplevel):
    def __init__(self, parent_dialog: "CategoriesDialog", cat: dict):
        super().__init__(parent_dialog)
        self.parent = parent_dialog
        self.ws = parent_dialog.ws
        self.cat = cat
        self.title("Удаление категории")
        self.transient(parent_dialog)
        self.resizable(False, False)

        body = ttk.Frame(self, padding=16)
        body.pack(fill="both", expand=True)

        ttk.Label(
            body,
            justify="left",
            text=(f"Категория «{cat['title']}» — товаров: "
                  f"{len(cat['products'])}.\n"
                  "Что сделать с товарами?"),
        ).grid(row=0, column=0, columnspan=3, sticky="w", pady=(0, 12))

        ttk.Label(body, text="Перенести в:").grid(row=1, column=0, sticky="w",
                                                  pady=4)
        others = [c for c in self.ws.catalog["categories"]
                  if c["id"] != cat["id"]]
        self._other_ids = [c["id"] for c in others]
        self.f_target = ttk.Combobox(
            body, state="readonly", width=30,
            values=[c["title"] for c in others],
        )
        self.f_target.grid(row=1, column=1, sticky="ew", padx=(8, 8), pady=4)
        if others:
            self.f_target.current(0)
        ttk.Button(body, text="Перенести и удалить",
                   command=self._move_and_delete).grid(row=1, column=2, pady=4)

        ttk.Button(body, text="Удалить вместе с товарами",
                   command=self._delete_with_products).grid(
            row=2, column=0, columnspan=2, sticky="w", pady=(12, 0))
        ttk.Button(body, text="Отмена", command=self._close).grid(
            row=2, column=2, sticky="e", pady=(12, 0))

        self.error = ttk.Label(body, text="", foreground="#b00")
        self.error.grid(row=3, column=0, columnspan=3, sticky="w",
                        pady=(10, 0))

        if not others:
            self.error.configure(text="Нельзя удалить последнюю категорию.")
            for child in body.winfo_children():
                if isinstance(child, ttk.Button) and "Отмена" not in child.cget("text"):
                    child.configure(state="disabled")
            self.f_target.configure(state="disabled")

        self.update_idletasks()
        x = (parent_dialog.winfo_rootx()
             + (parent_dialog.winfo_width() - self.winfo_width()) // 2)
        y = (parent_dialog.winfo_rooty()
             + (parent_dialog.winfo_height() - self.winfo_height()) // 2)
        self.geometry(f"+{max(0, x)}+{max(0, y)}")
        self.grab_set()

    def _move_and_delete(self) -> None:
        i = self.f_target.current()
        if not (0 <= i < len(self._other_ids)):
            self.error.configure(text="Выберите категорию-получатель.")
            return
        try:
            moved = self.ws.move_category_products(
                self.cat["id"], self._other_ids[i])
            self.ws.delete_category(self.cat["id"])
        except ValueError as exc:
            self.error.configure(text=str(exc))
            return
        self.parent._after_category_deleted(
            f"Категория «{self.cat['title']}» удалена, "
            f"перенесено товаров: {moved}"
        )
        self._close()

    def _delete_with_products(self) -> None:
        n = len(self.cat["products"])
        if not messagebox.askyesno(
            "Удаление с товарами",
            f"Удалить категорию «{self.cat['title']}» вместе "
            f"с {n} товар(ами)?\n\n"
            "Карточки товаров и файлы фото будут удалены безвозвратно.",
            parent=self,
        ):
            return
        try:
            self.ws.delete_category_with_products(self.cat["id"])
        except ValueError as exc:
            self.error.configure(text=str(exc))
            return
        self.parent._after_category_deleted(
            f"Категория «{self.cat['title']}» удалена вместе с товарами: {n}"
        )
        self._close()

    def _close(self) -> None:
        try:
            self.grab_release()
        except tk.TclError:
            pass
        self.destroy()
        try:
            self.parent.grab_set()
        except tk.TclError:
            pass


# ===========================================================================
# Окно предпросмотра грамматических исправлений
# ===========================================================================

def _repl_display(value: str) -> str:
    """Как показывать замену в списке."""
    if not value.strip():
        return "(ничего — удалить)"
    return value


class GrammarResultsDialog(tk.Toplevel):
    """Предпросмотр: где ошибка, что было, что станет; галочки и замены."""

    def __init__(self, app: EditorApp, segments: list, results: list):
        super().__init__(app)
        self.app = app
        self.segments = segments
        self.title("Проверка грамматики — предпросмотр")
        self.transient(app)
        self.grab_set()
        self.geometry("940x640")
        self.minsize(760, 480)

        # плоский список проблем
        self.issues: list[dict] = []
        for si, matches in enumerate(results):
            text = segments[si]["text"]
            for m in matches:
                o, l = m["offset"], m["length"]
                reps = m["replacements"]
                self.issues.append({
                    "si": si, "offset": o, "length": l,
                    "fragment": text[o:o + l],
                    "replacements": reps,
                    "message": m["message"], "rule": m["rule"],
                    # без варианта замены исправить автоматически нельзя
                    "checked": bool(reps),
                    "choice": 0 if reps else -1,
                })

        top = ttk.Frame(self, padding=(10, 8))
        top.pack(fill="x")
        ttk.Label(
            top, wraplength=900, justify="left",
            text=(f"Найдено ошибок: {len(self.issues)}. "
                  "Галочкой (колонка «✓») отмечено, что исправить; "
                  "клик по строке — контекст и выбор замены. "
                  "«Применить» изменит только отмеченное."),
        ).pack(anchor="w")

        mid = ttk.Frame(self, padding=(10, 0))
        mid.pack(fill="both", expand=True)
        cols = ("check", "where", "was", "became")
        self.tree = ttk.Treeview(mid, columns=cols, show="headings",
                                 selectmode="browse")
        heads = {"check": ("✓", 30), "where": ("Где", 240),
                 "was": ("Было", 250), "became": ("Стало", 250)}
        for c, (txt, w) in heads.items():
            self.tree.heading(c, text=txt)
            self.tree.column(c, width=w, anchor="w",
                             stretch=(c != "check"))
        vsb = ttk.Scrollbar(mid, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=vsb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        vsb.pack(side="right", fill="y")
        self.tree.bind("<Button-1>", self._on_click)
        self.tree.bind("<<TreeviewSelect>>", self._on_select)
        self._shown: int | None = None

        bottom = ttk.Frame(self, padding=10)
        bottom.pack(fill="x")
        self.detail = ttk.Label(bottom, text="Выберите строку выше.",
                                wraplength=900, justify="left")
        self.detail.pack(anchor="w")
        repl_row = ttk.Frame(bottom)
        repl_row.pack(anchor="w", pady=(6, 0))
        ttk.Label(repl_row, text="Замена:").pack(side="left")
        self.f_repl = ttk.Combobox(repl_row, state="readonly", width=62)
        self.f_repl.pack(side="left", padx=(6, 0))
        self.f_repl.bind("<<ComboboxSelected>>", self._on_repl)

        btns = ttk.Frame(bottom)
        btns.pack(fill="x", pady=(10, 0))
        ttk.Button(btns, text="Отметить все",
                   command=self._check_all).pack(side="left")
        ttk.Button(btns, text="Снять все",
                   command=self._uncheck_all).pack(side="left", padx=(6, 0))
        self.btn_apply = ttk.Button(btns, text="Применить",
                                    command=self._apply)
        self.btn_apply.pack(side="right")
        ttk.Button(btns, text="Закрыть",
                   command=self.destroy).pack(side="right", padx=(0, 6))

        self._fill()
        self._update_apply_btn()
        self.protocol("WM_DELETE_WINDOW", self.destroy)

    # -- строки ------------------------------------------------------------

    def _row_values(self, iss: dict) -> tuple:
        if iss["checked"] and 0 <= iss["choice"] < len(iss["replacements"]):
            became = _repl_display(iss["replacements"][iss["choice"]])
        else:
            became = "— пропустить —"
        where = self.segments[iss["si"]]["where"]
        return ("✓" if iss["checked"] else "", where,
                iss["fragment"], became)

    def _fill(self) -> None:
        self.tree.delete(*self.tree.get_children())
        for i, iss in enumerate(self.issues):
            self.tree.insert("", "end", iid=str(i),
                             values=self._row_values(iss))

    def _refresh_row(self, iid: str) -> None:
        iss = self.issues[int(iid)]
        self.tree.item(iid, values=self._row_values(iss))

    def _on_click(self, event) -> None:
        iid = self.tree.identify_row(event.y)
        if not iid:
            return
        if self.tree.identify_column(event.x) == "#1":
            iss = self.issues[int(iid)]
            if iss["replacements"]:
                iss["checked"] = not iss["checked"]
                if iss["checked"] and iss["choice"] < 0:
                    iss["choice"] = 0
                self._refresh_row(iid)
                self._update_apply_btn()

    def _on_select(self, _event=None) -> None:
        sel = self.tree.selection()
        if sel:
            self._show_issue(sel[0])

    def _show_issue(self, iid: str) -> None:
        self._shown = int(iid)
        iss = self.issues[self._shown]
        text = self.segments[iss["si"]]["text"]
        o, l = iss["offset"], iss["length"]
        before = text[max(0, o - 60):o]
        after = text[o + l:o + l + 60]
        ctx = (("…" if o > 60 else "") + before + "«" + iss["fragment"]
               + "»" + after + ("…" if o + l + 60 < len(text) else ""))
        why = iss["message"] or iss["rule"] or "Ошибка"
        self.detail.configure(
            text=f"{self.segments[iss['si']]['where']}\n{ctx}\n→ {why}")
        vals = (["— не исправлять —"]
                + [_repl_display(r) for r in iss["replacements"]])
        self.f_repl.configure(values=vals)
        sel = 0 if not iss["checked"] else iss["choice"] + 1
        if 0 <= sel < len(vals):
            self.f_repl.current(sel)

    def _on_repl(self, _event=None) -> None:
        if self._shown is None:
            return
        idx = self.f_repl.current()
        iss = self.issues[self._shown]
        if idx <= 0:
            iss["checked"] = False
        else:
            iss["checked"] = True
            iss["choice"] = idx - 1
        self._refresh_row(str(self._shown))
        self._update_apply_btn()

    def _check_all(self) -> None:
        for iss in self.issues:
            if iss["replacements"]:
                iss["checked"] = True
                if iss["choice"] < 0:
                    iss["choice"] = 0
        self._redraw_all()

    def _uncheck_all(self) -> None:
        for iss in self.issues:
            iss["checked"] = False
        self._redraw_all()

    def _redraw_all(self) -> None:
        for i in range(len(self.issues)):
            self._refresh_row(str(i))
        self._update_apply_btn()

    def _checked_count(self) -> int:
        return sum(1 for i in self.issues if i["checked"])

    def _update_apply_btn(self) -> None:
        n = self._checked_count()
        self.btn_apply.configure(
            text=f"Применить отмеченные ({n})",
            state="normal" if n else "disabled",
        )

    # -- применение --------------------------------------------------------

    def _apply(self) -> None:
        n = self._checked_count()
        if not n:
            return
        new_texts = [seg["text"] for seg in self.segments]
        by_seg: dict[int, list[dict]] = {}
        for iss in self.issues:
            if iss["checked"] and 0 <= iss["choice"] < len(iss["replacements"]):
                by_seg.setdefault(iss["si"], []).append({
                    "offset": iss["offset"],
                    "length": iss["length"],
                    "value": iss["replacements"][iss["choice"]],
                })
        for si, fixes in by_seg.items():
            new_texts[si] = apply_fixes(new_texts[si], fixes)

        changed = self.app._apply_grammar_fixes(self.segments, new_texts)
        self.destroy()
        messagebox.showinfo(
            "Грамматика",
            f"Исправлено текстов: {changed}.\n"
            "Предыдущая версия каталога — catalog.json.bak.",
            parent=self.app,
        )


# ===========================================================================
# Пакетная замена фото: предпросмотр и применение
# ===========================================================================

def _checker_draw(canvas: tk.Canvas) -> None:
    """Шахматный фон — видно прозрачные области фото."""
    w = canvas.winfo_reqwidth()
    h = canvas.winfo_reqheight()
    sq = 8
    for i, x in enumerate(range(0, w, sq)):
        for j, y in enumerate(range(0, h, sq)):
            if (i + j) % 2:
                canvas.create_rectangle(
                    x, y, x + sq, y + sq,
                    fill="#dcdcdc", outline="#dcdcdc")


def _thumb_show(canvas: tk.Canvas, path: Path) -> None:
    """Миниатюра файла на канвасе (альфа-канал виден на шахматке)."""
    img = Image.open(path).convert("RGBA")
    img.thumbnail((canvas.winfo_reqwidth(), canvas.winfo_reqheight()))
    photo = ImageTk.PhotoImage(img)
    canvas.image = photo  # ссылка, чтобы сборщик мусора не удалил
    canvas.create_image(
        (canvas.winfo_reqwidth() - photo.width()) // 2,
        (canvas.winfo_reqheight() - photo.height()) // 2,
        anchor="nw", image=photo)


class BatchReplaceDialog(tk.Toplevel):
    """Предпросмотр пакетной замены: файл → товар, галочки, переназначение."""

    def __init__(self, app, files):
        super().__init__(app)
        self.app = app
        self.files = list(files)
        self.products = app._products()
        self.rows: list[dict] = []

        self.title("Заменить фото пачкой")
        self.geometry("940x620")
        self.transient(app)
        self.grab_set()

        tk.Label(
            self, justify="left", anchor="w",
            text=(f"Файлов: {len(files)}. Отметьте, что заменить: слева — "
                  "старое фото, справа — новое (прозрачный фон виден на "
                  "шахматке). Товар переназначается в списке."),
        ).pack(fill="x", padx=12, pady=(10, 6))

        body = tk.Frame(self)
        body.pack(fill="both", expand=True, padx=12)

        canvas = tk.Canvas(body, highlightthickness=0)
        vsb = tk.Scrollbar(body, orient="vertical", command=canvas.yview)
        canvas.configure(yscrollcommand=vsb.set)
        vsb.pack(side="right", fill="y")
        canvas.pack(side="left", fill="both", expand=True)

        inner = tk.Frame(canvas)
        win = canvas.create_window((0, 0), window=inner, anchor="nw")
        inner.bind("<Configure>",
                   lambda _e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.bind("<Configure>",
                    lambda e: canvas.itemconfigure(win, width=e.width))

        seen: dict[str, int] = {}
        for src in self.files:
            self._add_row(inner, src, seen)

        bottom = tk.Frame(self)
        bottom.pack(fill="x", padx=12, pady=(8, 12))
        self.btn_apply = tk.Button(bottom, text="Применить",
                                   command=self._apply)
        self.btn_apply.pack(side="right")
        tk.Button(bottom, text="Отмена",
                  command=self.destroy).pack(side="right", padx=8)
        self._update_count()

        canvas.bind_all("<MouseWheel>",
                        lambda e: canvas.yview_scroll(
                            int(-1 * (e.delta / 120)), "units"))

    def destroy(self) -> None:
        try:
            self.unbind_all("<MouseWheel>")
        except Exception:
            pass
        super().destroy()

    # -- строки ------------------------------------------------------------

    def _index_of(self, slug) -> int | None:
        if not slug:
            return None
        for i, p in enumerate(self.products):
            if p.get("slug") == slug:
                return i
        return None

    def _add_row(self, parent, src: Path, seen: dict) -> None:
        cands = match_source_base(src.stem, self.products)
        slug = cands[0] if len(cands) == 1 else None
        dup = bool(slug and slug in seen)
        if slug:
            seen[slug] = seen.get(slug, 0) + 1

        row = tk.Frame(parent, bd=1, relief="groove", padx=6, pady=4)
        row.pack(fill="x", pady=3, padx=2)

        var = tk.BooleanVar(value=bool(slug) and not dup)
        tk.Checkbutton(row, variable=var,
                       command=self._update_count).pack(side="left")

        old_box = tk.Canvas(row, width=104, height=78, highlightthickness=0)
        old_box.pack(side="left", padx=(2, 6))
        self._draw_old(old_box, slug)

        tk.Label(row, text="→").pack(side="left")

        new_box = tk.Canvas(row, width=104, height=78, highlightthickness=0)
        new_box.pack(side="left", padx=(6, 8))
        _checker_draw(new_box)
        try:
            _thumb_show(new_box, src)
        except Exception:
            new_box.create_text(52, 39, text="не читается", fill="#c00")

        info = tk.Frame(row)
        info.pack(side="left", fill="both", expand=True)

        names = ["— не заменять —"] + [
            p.get("name") or p.get("slug", "") for p in self.products]
        combo = ttk.Combobox(info, values=names, state="readonly")
        combo.pack(fill="x")
        idx = self._index_of(slug)
        combo.current(0 if idx is None else idx + 1)

        rec = {"src": src, "var": var, "slug": slug, "box": old_box,
               "combo": combo, "dup": dup}
        combo.bind("<<ComboboxSelected>>",
                   lambda _e, r=rec: self._on_combo(r))

        note = tk.Label(info, anchor="w", fg="#666")
        note.pack(fill="x")
        rec["note"] = note
        self.rows.append(rec)
        self._update_note(rec)

    def _draw_old(self, box: tk.Canvas, slug) -> None:
        box.delete("all")
        _checker_draw(box)
        if not slug:
            box.create_text(52, 39, text="—", fill="#888")
            return
        path = self.app.ws.image_path(slug)
        if path.exists():
            try:
                _thumb_show(box, path)
                return
            except Exception:
                pass
        box.create_text(52, 39, text="нет фото", fill="#888")

    def _update_note(self, rec: dict) -> None:
        parts = [f"файл: {rec['src'].name}"]
        if not rec["slug"]:
            parts.append("· без совпадения — выберите товар вручную")
        elif rec["dup"]:
            parts.append("· дубль товара — галочка снята")
        rec["note"].configure(text="   ".join(parts))

    def _on_combo(self, rec: dict) -> None:
        i = rec["combo"].current()
        rec["slug"] = None if i <= 0 else self.products[i - 1].get("slug")
        rec["dup"] = False
        self._draw_old(rec["box"], rec["slug"])
        self._update_note(rec)
        self._update_count()

    # -- применение --------------------------------------------------------

    def _checked(self) -> list:
        return [r for r in self.rows if r["var"].get() and r["slug"]]

    def _update_count(self) -> None:
        n = len(self._checked())
        self.btn_apply.configure(
            text=f"Применить ({n})",
            state="normal" if n else "disabled",
        )

    def _apply(self) -> None:
        pending = self._checked()
        if not pending:
            messagebox.showinfo(
                "Нечего применять", "Отметьте хотя бы одну замену.",
                parent=self)
            return
        replaced: list = []
        failed = 0
        for rec in pending:
            try:
                self.app.ws.replace_image(rec["src"], rec["slug"])
                replaced.append(rec["slug"])
            except Exception:
                failed += 1
        unmatched = sum(1 for r in self.rows if not r["slug"])
        skipped = sum(1 for r in self.rows
                      if r["slug"] and not r["var"].get())
        stats = (f"заменено фото — {len(replaced)}"
                 + (f", пропущено — {skipped}" if skipped else "")
                 + (f", без совпадения — {unmatched}" if unmatched else "")
                 + (f", ошибок — {failed}" if failed else ""))
        self.destroy()
        self.app._batch_done(replaced, stats)


# ===========================================================================
# Окно экспорта
# ===========================================================================

class ExportDialog(tk.Toplevel):
    """Папка назначения + пережим в квадрат (по выбору, при каждом экспорте)."""

    def __init__(self, app):
        super().__init__(app)
        self.app = app
        self.title("Экспорт")
        self.transient(app)
        self.grab_set()
        self.resizable(False, False)

        cfg = _load_app_cfg()
        saved_side = int(cfg.get("export_square") or 768)
        self.dest = tk.StringVar(
            value=cfg.get("last_export_dir") or str(_app_dir()))
        self.square_on = tk.BooleanVar(value=saved_side > 0)
        self.square_side = tk.StringVar(value=str(saved_side or 768))

        body = ttk.Frame(self, padding=14)
        body.pack(fill="both", expand=True)

        ttk.Label(body, text="Папка назначения:").grid(
            row=0, column=0, sticky="w")
        folder = ttk.Frame(body)
        folder.grid(row=1, column=0, columnspan=3, sticky="ew",
                    pady=(2, 10))
        folder.columnconfigure(0, weight=1)
        ttk.Entry(folder, textvariable=self.dest).grid(
            row=0, column=0, sticky="ew")
        ttk.Button(folder, text="Обзор…", command=self._pick).grid(
            row=0, column=1, padx=(6, 0))

        ttk.Checkbutton(
            body,
            text="Пережимать в квадрат при экспорте (без обрезки,",
            variable=self.square_on, command=self._toggle,
        ).grid(row=2, column=0, columnspan=3, sticky="w")
        ttk.Label(
            body, text="прозрачные поля по краям)", foreground="#777",
        ).grid(row=3, column=0, columnspan=3, sticky="w")

        side_row = ttk.Frame(body)
        side_row.grid(row=4, column=0, columnspan=3, sticky="w",
                      pady=(8, 0))
        ttk.Label(side_row, text="Сторона, px:").pack(side="left")
        self.f_side = ttk.Spinbox(
            side_row, from_=64, to=4096, increment=8, width=7,
            textvariable=self.square_side)
        self.f_side.pack(side="left", padx=(6, 0))

        btns = ttk.Frame(body)
        btns.grid(row=5, column=0, columnspan=3, sticky="e", pady=(16, 0))
        ttk.Button(btns, text="Экспорт", command=self._run).pack(side="right")
        ttk.Button(btns, text="Отмена", command=self.destroy).pack(
            side="right", padx=(0, 8))

        self._toggle()
        self.bind("<Escape>", lambda _e: self.destroy())

    def _toggle(self) -> None:
        self.f_side.configure(
            state="normal" if self.square_on.get() else "disabled")

    def _pick(self) -> None:
        start = self.dest.get() or str(_app_dir())
        chosen = filedialog.askdirectory(
            title="Куда выгрузить products.js и картинки?",
            initialdir=start, parent=self)
        if chosen:
            self.dest.set(chosen)

    def _run(self) -> None:
        dest = (self.dest.get() or "").strip()
        if not dest:
            messagebox.showerror("Ошибка", "Укажите папку назначения.",
                                 parent=self)
            return
        path = Path(dest).expanduser()
        if not path.is_absolute():
            path = _app_dir() / path
        square = None
        if self.square_on.get():
            try:
                square = int(str(self.square_side.get()).strip())
                if not (64 <= square <= 4096):
                    raise ValueError
            except ValueError:
                messagebox.showerror(
                    "Ошибка", "Сторона квадрата: 64–4096 px.",
                    parent=self)
                return
        cfg = _load_app_cfg()
        cfg["last_export_dir"] = str(path)
        cfg["export_square"] = square or 0
        _save_app_cfg(cfg)
        self.destroy()
        self.app._run_export(path, square)


# ===========================================================================

def main() -> None:
    app = EditorApp()
    app.mainloop()


if __name__ == "__main__":
    main()
