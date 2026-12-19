#!/usr/bin/env python3
"""TikTok LIVE Native — GTK4 GUI. Preview, local A/V test and real TikTok LIVE share one GStreamer engine."""
import os, sys; sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # works with python3 -P too
from i18n import tr
import json, subprocess, threading, time
import gi
gi.require_version("Gtk", "4.0"); gi.require_version("Gdk", "4.0"); gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, GLib, Gtk
from chat_overlay import chat_view
import engine as E
import obs_launcher as OL
from gi.repository import Gst  # initialised by engine
import tiktok

MAX_RETRIES = 5


def esc(s): return GLib.markup_escape_text(str(s))


class ChatPanel(Gtk.Box):
    """Viewers + chat of the running LIVE, docked in the app, plus an optional translucent always-on-top overlay
    (chat_overlay.py, separate XWayland process) to read it over the window being streamed."""
    def __init__(self, log, cfg):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=6, width_request=360, visible=False)
        self.log = log; self.cfg = cfg; self.view = None; self.user = None; self.proc = None
        head = Gtk.Box(spacing=6); self.append(head)
        t = Gtk.Label(label=tr("Espectadores y chat"), xalign=0, hexpand=True); t.add_css_class("heading"); head.append(t)
        self.b_overlay = Gtk.ToggleButton(label=tr("Superponer"), active=cfg["chat_overlay"],
                                          tooltip_text=tr("Mostrar u ocultar el chat semitransparente siempre encima (se recuerda)"))
        self.b_overlay.connect("toggled", self.on_toggle); head.append(self.b_overlay)

    def on_toggle(self, b):
        self.cfg["chat_overlay"] = b.get_active(); E.save_cfg(self.cfg)
        self.log("CHAT_OVERLAY=" + ("SHOWN" if b.get_active() else "HIDDEN")); self.sync_overlay()

    def load(self, user):
        if self.view: self.remove(self.view)
        self.user = user; self.view = chat_view(user, self.log); self.append(self.view); self.set_visible(True)
        self.stop_overlay(); self.sync_overlay()

    def sync_overlay(self):
        alive = self.proc and self.proc.poll() is None
        if self.b_overlay.get_active() and self.user and not alive:
            self.proc = subprocess.Popen([sys.executable, str(E.HERE / "chat_overlay.py"), self.user], stdout=subprocess.DEVNULL,
                                         stderr=subprocess.DEVNULL, env={**os.environ, "GDK_BACKEND": "x11"})
            self.log("CHAT_OVERLAY=STARTED"); proc = self.proc
            def closed_by_user():  # its ✕ = "hide": reflect it on the toggle (and remember it)
                if self.proc is not proc: return False
                if proc.poll() is None: return True
                self.proc = None; self.b_overlay.set_active(False); return False
            GLib.timeout_add_seconds(1, closed_by_user)
        elif not self.b_overlay.get_active(): self.stop_overlay()

    def stop_overlay(self):
        proc, self.proc = self.proc, None  # cleared first: an app-initiated stop is not a user "hide"
        if proc and proc.poll() is None: proc.terminate(); self.log("CHAT_OVERLAY=STOPPED")


class Win:
    def __init__(self, app):
        self.cfg = E.load_cfg(); self.cams = E.list_cameras(); self.mics = E.list_mics()
        self.portal = None; self.portal_ready = False; self.eng = None; self.mode = "idle"
        self.live_url = None; self.room = None; self.retries = 0; self._rebuild = 0; self.cam_now = None
        self.win = Adw.ApplicationWindow(application=app, title=f"TikTok LIVE Native {E.VERSION}", default_width=1180, default_height=820)
        self.win.connect("close-request", self.on_close)
        self.log = E.Log("app.log", fresh=False, echo=self.append_log)
        self.log(tr("=== TikTok LIVE Native {version} · inicio ===", version=E.VERSION))
        if os.environ.get("TTLN_APPDIR") and E.install_appimage_thumbnailer(): self.log("THUMBNAILER=INSTALLED")
        self.build()
        self.refresh_session(); self.sync_ui()
        if self.cfg["screen"] and E.ScreenPortal.TOKEN.exists(): self.pick_screen(forget=False)  # restores last choice, no dialog
        else: self.schedule_rebuild()
        self.win.present()
        if os.environ.get("APPIMAGE"): threading.Thread(target=self.check_update, daemon=True).start()

    def check_update(self):
        tag, url = E.check_update()
        if tag: GLib.idle_add(self.update_available, tag, url)

    def update_available(self, tag, url):
        self.log(f"UPDATE_AVAILABLE {tag}")
        t = Adw.Toast(title=tr("Hay una versión nueva: {tag}", tag=tag), button_label=tr("Descargar"), timeout=0)
        t.connect("button-clicked", lambda *_: subprocess.Popen(["xdg-open", url], env=E.host_env()))
        self.toasts.add_toast(t)

    def on_install(self, *_):
        ok, how = E.install_desktop_entry(); self.log(f"DESKTOP_ENTRY={how}")
        self.toasts.add_toast(Adw.Toast(title=tr("Ya está en el cajón de aplicaciones") if ok else tr("No se pudo instalar: {reason}", reason=how)))

    # ------------------------------------------------------------ UI
    def build(self):
        tv = Adw.ToolbarView(); tv.add_top_bar(Adw.HeaderBar())
        self.toasts = Adw.ToastOverlay(child=tv); self.win.set_content(self.toasts)
        root = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12, margin_top=6, margin_bottom=12, margin_start=12, margin_end=12)
        tv.set_content(root)

        left = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18, width_request=430)
        sc = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, child=left); root.append(sc)
        self.settings = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)

        g = Adw.PreferencesGroup(title="TikTok"); left.append(g)
        self.row_session = Adw.ActionRow(title=tr("Sesión")); g.add(self.row_session)
        b = Gtk.Button(label=tr("Comprobar"), valign=Gtk.Align.CENTER); b.connect("clicked", lambda *_: self.refresh_session())
        self.row_session.add_suffix(b)
        self.e_title = Adw.EntryRow(title=tr("Título del LIVE"), text=self.cfg["title"]); g.add(self.e_title)
        self.e_title.connect("changed", lambda e: (self.cfg.__setitem__("title", e.get_text().strip()), E.save_cfg(self.cfg)))
        sw = Adw.SwitchRow(title=tr("Grabar el LIVE"), subtitle=tr("Copia exacta de lo emitido en {folder}", folder=E.recordings_dir()), active=self.cfg["record_live"])
        sw.connect("notify::active", lambda r, _: (self.cfg.__setitem__("record_live", r.get_active()), E.save_cfg(self.cfg))); g.add(sw)
        b = Gtk.Button(icon_name="folder-open-symbolic", tooltip_text=tr("Abrir carpeta de grabaciones"), valign=Gtk.Align.CENTER)
        b.connect("clicked", lambda *_: subprocess.Popen(["xdg-open", str(E.recordings_dir())], env=E.host_env())); sw.add_suffix(b)
        g.add(Adw.ActionRow(title="LIVE", subtitle=tr("Se confirma al pulsar Iniciar LIVE: TikTok crea la sala en ese momento, no antes.")))
        has_obs = bool(OL.obs_binary())
        self.c_engine = self.combo(tr("Emitir con"), [tr("La app"), tr("OBS integrado") if has_obs else tr("OBS integrado (no disponible)")],
                                   1 if self.cfg["engine"] == "obs" and has_obs else 0,
                                   lambda i: self.set("engine", "obs" if i == 1 and has_obs else "app"))
        self.c_engine.set_subtitle(tr("OBS abre con la misma escena, la clave puesta y emitiendo") if has_obs else
                                   tr("OBS va incluido en el AppImage")); g.add(self.c_engine)
        row = Adw.ActionRow(title=tr("Datos para OBS"), subtitle=tr("Servidor y clave para pegar en tu propio OBS (crea la sala en TikTok)"))
        self.b_obs = Gtk.Button(label=tr("Datos para OBS"), valign=Gtk.Align.CENTER); self.b_obs.connect("clicked", self.on_obs)
        row.add_suffix(self.b_obs); g.add(row)
        if os.environ.get("APPIMAGE"):
            row = Adw.ActionRow(title=tr("Instalar en el sistema"), subtitle=tr("Añade la app al cajón de aplicaciones"))
            b = Gtk.Button(label=tr("Instalar"), valign=Gtk.Align.CENTER); b.connect("clicked", self.on_install)
            row.add_suffix(b); g.add(row)
        left.append(self.settings)

        g = Adw.PreferencesGroup(title=tr("Vídeo")); self.settings.append(g)
        self.c_format = self.combo(tr("Formato"), [E.FORMAT_NAMES[k] for k in E.FORMATS], list(E.FORMATS).index(self.cfg["orientation"]),
                                   lambda i: self.set("orientation", list(E.FORMATS)[i])); g.add(self.c_format)
        self.s_screen = self.switch(tr("Pantalla / ventana"), "screen"); g.add(self.s_screen)
        self.row_pick = Adw.ActionRow(title=tr("Captura de pantalla"), subtitle=tr("No seleccionada")); g.add(self.row_pick)
        b = Gtk.Button(label=tr("Seleccionar…"), valign=Gtk.Align.CENTER); b.connect("clicked", lambda *_: self.pick_screen(forget=True))
        self.row_pick.add_suffix(b)
        self.s_camera = self.switch(tr("Cámara"), "camera"); g.add(self.s_camera)
        names = [f"{c['name']} ({c['path']})" for c in self.cams] or [tr("No detectada")]
        idx = next((i for i, c in enumerate(self.cams) if c["path"] == self.cfg["camera_device"]), 0)
        if self.cams and not self.cfg["camera_device"]: self.cfg["camera_device"] = self.cams[0]["path"]
        self.c_cam = self.combo(tr("Dispositivo de cámara"), names, idx, lambda i: self.cams and self.set_camera(self.cams[i]["path"]))
        g.add(self.c_cam)
        self.c_mode = Adw.ComboRow(title=tr("Resolución de cámara")); g.add(self.c_mode)
        self.c_mode.connect("notify::selected", self.on_mode); self.fill_modes()
        if not self.cams: self.cfg["camera"] = False; self.s_camera.set_sensitive(False)
        self.row_layout = Adw.ActionRow(title="Layout"); g.add(self.row_layout)

        g = Adw.PreferencesGroup(title="Audio"); self.settings.append(g)
        self.s_mic = self.switch(tr("Micrófono"), "microphone"); g.add(self.s_mic)
        r = self.switch(tr("Audio del equipo"), "desktop_audio"); r.set_subtitle(tr("Lo que suena en tu PC (juego, navegador…), mezclado con el micrófono"))
        g.add(r)
        mnames = [tr("Predeterminado del sistema")] + [d for _, d in self.mics]
        midx = next((i + 1 for i, m in enumerate(self.mics) if m[0] == self.cfg["mic_device"]), 0)
        g.add(self.combo(tr("Dispositivo de micrófono"), mnames, midx, lambda i: self.set("mic_device", self.mics[i - 1][0] if i else "")))

        g = Adw.PreferencesGroup(title=tr("Calidad")); self.settings.append(g)
        g.add(self.combo("FPS / bitrate", [E.QUALITY_NAMES[k] for k in E.QUALITY], list(E.QUALITY).index(self.cfg["quality"]),
                         lambda i: self.set("quality", list(E.QUALITY)[i])))

        # PiP stays editable during LIVE: it moves compositor pads without rebuilding the pipeline.
        self.g_pip = Adw.PreferencesGroup(title=tr("Cámara PiP"),
                                          description=tr("Arrástrala con el ratón en la vista previa; rueda = tamaño. Se aplica en directo."))
        left.append(self.g_pip); self.pip_rows = {}; self._syncing = False; self._pip_save = 0
        corners = Gtk.Box(spacing=6, homogeneous=True, margin_bottom=6)
        for label, fx, fy in ((tr("↖ Arriba izq."), 0, 0), (tr("↗ Arriba der."), 1, 0), (tr("↙ Abajo izq."), 0, 1), (tr("↘ Abajo der."), 1, 1)):
            b = Gtk.Button(label=label); b.connect("clicked", lambda _b, fx=fx, fy=fy: self.set_pip(pip_x=fx, pip_y=fy)); corners.append(b)
        self.g_pip.add(corners)
        for title, key in ((tr("Tamaño (% del ancho)"), "pip_size"), (tr("Posición X (0 izq. – 100 der.)"), "pip_x"), (tr("Posición Y (0 arriba – 100 abajo)"), "pip_y")):
            r = Adw.SpinRow.new_with_range(5 if key == "pip_size" else 0, 100, 1); r.set_title(title); self.pip_rows[key] = r
            r.set_value(round(self.cfg[key] * 100)); r.connect("notify::value", self.on_pip, key); self.g_pip.add(r)

        right = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10, hexpand=True); root.append(right)
        self.chat = ChatPanel(self.log, self.cfg); root.append(self.chat)
        self.sources = Gtk.Label(xalign=0, wrap=True); right.append(self.sources)
        ov = Gtk.Overlay(vexpand=True)
        self.aspect = Gtk.AspectFrame(obey_child=False, vexpand=True, hexpand=True)
        self.picture = Gtk.Picture(content_fit=Gtk.ContentFit.CONTAIN); self.picture.add_css_class("view")
        drag = Gtk.GestureDrag(); drag.connect("drag-begin", self.drag_begin); drag.connect("drag-update", self.drag_update)
        self.picture.add_controller(drag); self._drag = None
        scroll = Gtk.EventControllerScroll(flags=Gtk.EventControllerScrollFlags.VERTICAL)
        scroll.connect("scroll", lambda c, dx, dy: E.layout(self.cfg) == "pip" and
                       self.set_pip(pip_size=min(max(self.cfg["pip_size"] - dy * 0.02, 0.05), 1.0)))
        self.picture.add_controller(scroll)
        self.aspect.set_child(self.picture); ov.set_child(self.aspect)
        self.overlay = Gtk.Label(wrap=True, justify=Gtk.Justification.CENTER, halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER)
        self.overlay.add_css_class("title-3"); ov.add_overlay(self.overlay); right.append(ov)

        btns = Gtk.Box(spacing=8, homogeneous=True); right.append(btns)
        self.b_test = Gtk.Button(label=tr("PROBAR LOCALMENTE (8 s)")); self.b_test.connect("clicked", self.on_test)
        self.b_live = Gtk.Button(label=tr("INICIAR LIVE")); self.b_live.add_css_class("suggested-action"); self.b_live.connect("clicked", self.on_live)
        self.b_stop = Gtk.Button(label=tr("DETENER LIVE")); self.b_stop.add_css_class("destructive-action"); self.b_stop.connect("clicked", self.on_stop)
        for b in (self.b_test, self.b_live, self.b_stop): b.add_css_class("pill"); btns.append(b)
        self.status = Gtk.Label(xalign=0, wrap=True); self.status.add_css_class("heading"); right.append(self.status)
        self.logview = Gtk.TextView(editable=False, monospace=True, cursor_visible=False, wrap_mode=Gtk.WrapMode.CHAR)
        right.append(Gtk.ScrolledWindow(child=self.logview, min_content_height=140))

    def cam_modes(self):
        cam = next((c for c in self.cams if c["path"] == self.cfg["camera_device"]), None)
        return sorted(cam["modes"], key=lambda m: (m["w"] * m["h"], m["fps"]), reverse=True) if cam else []

    def fill_modes(self):
        """Modes of the selected camera; index 0 = automatic (validated pick)."""
        modes = self.cam_modes(); self._filling = True
        cam = next((c for c in self.cams if c["path"] == self.cfg["camera_device"]), None)
        self.c_mode.set_model(Gtk.StringList.new([tr("Automática ({mode})", mode=cam['label']) if cam else tr("Automática")] + [m["label"] for m in modes]))
        self.c_mode.set_selected(next((i + 1 for i, m in enumerate(modes) if m["label"] == self.cfg["camera_mode"]), 0))
        self._filling = False

    def on_mode(self, row, _):
        if getattr(self, "_filling", False): return
        i = row.get_selected(); modes = self.cam_modes()
        self.set("camera_mode", modes[i - 1]["label"] if 0 < i <= len(modes) else "")

    def set_camera(self, path):
        if path == self.cfg["camera_device"]: return
        self.cfg["camera_mode"] = ""; self.set("camera_device", path); self.fill_modes()

    def combo(self, title, items, idx, cb):
        r = Adw.ComboRow(title=title, model=Gtk.StringList.new(items)); r.set_selected(idx)
        r.connect("notify::selected", lambda r, _: cb(r.get_selected())); return r

    def switch(self, title, key):
        r = Adw.SwitchRow(title=title, active=self.cfg[key]); r.connect("notify::active", lambda r, _: self.set(key, r.get_active())); return r

    def append_log(self, s):  # may be called from the TikTok request thread
        def add():
            buf = self.logview.get_buffer(); buf.insert(buf.get_end_iter(), s + "\n")
            self.logview.scroll_to_mark(buf.get_insert(), 0, False, 0, 0)
        GLib.idle_add(add)

    def set(self, key, val):
        if self.cfg[key] == val: return
        self.cfg[key] = val; E.save_cfg(self.cfg); self.sync_ui()
        if key == "screen" and val and not self.portal_ready: self.pick_screen(forget=False)
        else: self.schedule_rebuild()

    def sync_ui(self):
        c = self.cfg; lay = E.layout(c); W, H = E.FORMATS[c["orientation"]]
        self.aspect.set_ratio(W / H)
        self.row_layout.set_subtitle(E.LAYOUT_NAMES[lay])
        self.g_pip.set_visible(lay == "pip"); self.c_cam.set_sensitive(c["camera"]); self.c_mode.set_sensitive(c["camera"]); self.row_pick.set_sensitive(c["screen"])
        on = lambda b, m=tr("ACTIVADA"), f=tr("DESACTIVADA"): f"<b>{m}</b>" if b else f"<span alpha='60%'>{f}</span>"
        self.sources.set_markup(
            tr("Pantalla: {screen}   ·   Cámara: {camera}{device}   ·   Micrófono: {mic}   ·   Audio equipo: {audio}   ·   "
               "{width}×{height} @ {fps} fps · {bitrate} kbps",
            screen=on(c["screen"]), camera=on(c["camera"]), device=esc(" " + c["camera_device"]) if c["camera"] else "",
            mic=on(c['microphone'], tr('ACTIVADO'), tr('DESACTIVADO')), audio=on(c['desktop_audio'], tr('ACTIVADO'), tr('DESACTIVADO')),
            width=W, height=H, fps=E.QUALITY[c['quality']], bitrate=E.video_kbps(c)))
        busy = self.mode in ("test", "connecting", "live", "stopping")
        self.settings.set_sensitive(not busy)
        self.b_test.set_sensitive(not busy); self.b_live.set_sensitive(not busy); self.b_obs.set_sensitive(not busy)
        self.b_stop.set_sensitive(self.mode in ("connecting", "live"))

    def set_mode(self, mode, status=None):
        self.mode = mode
        if status is not None: self.status.set_markup(status)
        self.sync_ui()

    def ask(self, heading, body, ok, cb, danger=False):
        d = Adw.AlertDialog(heading=heading, body=body)
        d.add_response("cancel", tr("CANCELAR")); d.add_response("ok", ok)
        d.set_response_appearance("ok", Adw.ResponseAppearance.DESTRUCTIVE if danger else Adw.ResponseAppearance.SUGGESTED)
        d.set_default_response("cancel"); d.set_close_response("cancel")
        d.connect("response", lambda d, r: r == "ok" and cb()); d.present(self.win)

    def info(self, heading, body):
        d = Adw.AlertDialog(heading=heading, body=body); d.add_response("ok", tr("Aceptar")); d.present(self.win)

    # ------------------------------------------------------------ session / sources
    def refresh_session(self):
        s = tiktok.session_status()
        self.log("TIKTOK_SESSION=" + ("FOUND" if s["ok"] else "NOT_FOUND"))
        self.row_session.set_subtitle(tr("● Sesión iniciada ({browser}, caduca {expires})", browser=s['browser'], expires=s['expires']) if s["ok"] else
                                      tr("✕ Sin sesión: inicia sesión en tiktok.com con tu navegador y pulsa Comprobar"))
        return s["ok"]

    def pick_screen(self, forget):
        if self.mode in ("test", "connecting", "live", "stopping"): return
        def go():
            if self.portal: self.portal.close()
            self.portal_ready = False; self.row_pick.set_subtitle(tr("Esperando selector de GNOME…"))
            self.portal = E.ScreenPortal(self.log); self.portal.start(self.portal_ok, self.portal_err, forget=forget)
        self.stop_engine(go)  # the running pipeline uses the old session

    def portal_ok(self, portal):
        self.portal_ready = True
        self.row_pick.set_subtitle((tr("Pantalla completa") if portal.monitor else tr("Ventana")) + tr(" · PipeWire nodo {node}", node=portal.node))
        self.schedule_rebuild()

    def portal_err(self, msg):
        self.log("PORTAL=FAIL " + msg); self.portal_ready = False
        self.row_pick.set_subtitle(tr("No seleccionada · ") + msg); self.schedule_rebuild()

    def validate(self):
        c = self.cfg
        if not E.layout(c): return tr("Activa pantalla y/o cámara.")
        if c["screen"] and not self.portal_ready: return tr("Pantalla activada pero sin seleccionar: pulsa «Seleccionar…».")
        err, _ = E.check_devices(c, self.cams)
        return err and err[1]

    # ------------------------------------------------------------ engine / preview
    def attach(self, eng):
        """Show the engine's appsink frames in the preview picture (latest frame wins)."""
        self._shown = eng; self.picture.set_paintable(None)
        sink = eng.pipe.get_by_name("preview")
        if not sink: return
        def on_sample(s):  # streaming thread: copy the frame, paint it on the UI thread
            smp = s.emit("pull-sample"); st = smp.get_caps().get_structure(0); buf = smp.get_buffer()
            w, h = st.get_value("width"), st.get_value("height"); data = GLib.Bytes.new(buf.extract_dup(0, buf.get_size()))
            def paint():
                if self._shown is eng: self.picture.set_paintable(Gdk.MemoryTexture.new(w, h, Gdk.MemoryFormat.R8G8B8, data, buf.get_size() // h))
            GLib.idle_add(paint); return Gst.FlowReturn.OK
        sink.connect("new-sample", on_sample)

    def stop_engine(self, then):
        eng, self.eng = self.eng, None
        if eng: eng.stop(lambda: then and then())
        elif then: then()

    def schedule_rebuild(self):
        if self._rebuild: GLib.source_remove(self._rebuild)
        self._rebuild = GLib.timeout_add(300, self.rebuild_preview)

    def rebuild_preview(self):
        self._rebuild = 0
        if self.mode not in ("idle", "preview"): return False
        self.stop_engine(self.start_preview); return False

    def start_preview(self):
        self.mode = "idle"; err = self.validate()
        if err: self.overlay.set_text(err); self.overlay.set_visible(True); self.picture.set_paintable(None); return
        _, cam = E.check_devices(self.cfg, self.cams); self.cam_now = cam
        try:
            self.eng = E.Engine(self.cfg, "preview", E.Log("preview.log"), self.portal if self.cfg["screen"] else None, cam, E.preview_sink(self.cfg),
                                on_error=self.preview_error)
        except Exception as e: return self.preview_error(str(e))
        self.attach(self.eng); self.eng.start(); self.overlay.set_visible(False); self.set_mode("preview")

    def preview_error(self, err):
        self.log("PREVIEW_ERROR=" + err); self.eng = None; self.mode = "idle"
        self.overlay.set_text(tr("Preview detenida:\n") + err); self.overlay.set_visible(True)
        if "screen_src" in err: self.portal_ready = False; self.row_pick.set_subtitle(tr("La captura terminó · pulsa «Seleccionar…»"))

    def on_pip(self, row, _, key):
        if not self._syncing: self.set_pip(**{key: row.get_value() / 100})

    def set_pip(self, **kw):
        """Move/resize the camera PiP live (compositor pads only, no pipeline rebuild) and keep the spin rows in sync."""
        self.cfg.update(kw)
        if self.eng: self.eng.set_geometry(self.cfg, self.cam_now)
        self._syncing = True
        for k, v in kw.items(): self.pip_rows[k].set_value(round(v * 100))
        self._syncing = False
        if self._pip_save: GLib.source_remove(self._pip_save)
        self._pip_save = GLib.timeout_add(400, lambda: (setattr(self, "_pip_save", 0), E.save_cfg(self.cfg), False)[2])

    def drag_begin(self, g, x, y):
        """Grab the camera only if the press lands on it (preview fills the canvas aspect exactly)."""
        self._drag = None
        if E.layout(self.cfg) != "pip" or not self.picture.get_width(): return
        W, H = E.FORMATS[self.cfg["orientation"]]; sc = self.picture.get_width() / W
        cam = self.cam_now; bx, by, bw, bh = E.geometry(self.cfg, *(cam and (cam["w"], cam["h"]) or (16, 9)))["camera"]
        if bx <= x / sc <= bx + bw and by <= y / sc <= by + bh: self._drag = (bx, by, bw, bh, sc)

    def drag_update(self, g, dx, dy):
        if not self._drag: return
        bx, by, bw, bh, sc = self._drag
        fx, fy = E.pip_fractions(self.cfg, bx + dx / sc, by + dy / sc, bw, bh); self.set_pip(pip_x=fx, pip_y=fy)

    # ------------------------------------------------------------ local test
    def on_test(self, *_):
        err = self.validate()
        if err: return self.info(tr("No se puede probar"), err)
        self.ask(tr("Prueba local A/V (8 s)"), E.summary(self.cfg, self.cams) + tr("\n\nNo conecta con TikTok. Guarda logs/av-test.mkv."),
                 tr("PROBAR"), self.run_test)

    def run_test(self):
        self.set_mode("test", tr("Grabando prueba local de 8 s…"))
        tlog = E.Log("av-test.log", echo=self.append_log); tlog(tr("=== TikTok LIVE Native {version} · prueba A/V local (GUI) ===", version=E.VERSION))
        self.cam_now = E.check_devices(self.cfg, self.cams)[1]
        def go():
            eng = E.run_local_test(self.cfg, tlog, self.test_done, screen=self.portal if self.cfg["screen"] else None,
                                   cams=self.cams, preview=E.preview_sink(self.cfg))
            if eng: self.attach(eng)
        self.stop_engine(go)

    def test_done(self, ok, eng):
        lines = [l.split(" ", 1)[1] for l in (E.LOGS / "av-test.log").read_text().splitlines()
                 if l.split(" ", 1)[-1].split("=")[0] in ("SCREEN", "CAMERA", "MIC", "COMPOSITOR", "VIDEO_ENCODER", "AUDIO_ENCODER", "OUTPUT", "ERROR")]
        self.set_mode("idle", tr("✔ Prueba local correcta · logs/av-test.mkv") if ok else tr("✖ Prueba local fallida · logs/av-test.log"))
        self.info("AV_LOCAL_TEST=" + ("PASS" if ok else "FAIL"), "\n".join(lines))
        self.schedule_rebuild()

    # ------------------------------------------------------------ LIVE
    def on_live(self, *_):
        err = self.validate()
        if err: return self.info(tr("No se puede iniciar"), err)
        if not self.refresh_session(): return self.info(tr("Sin sesión TikTok"), tr("Inicia sesión en tiktok.com con tu navegador y vuelve a intentarlo."))
        body = E.summary(self.cfg, self.cams, "EMISIÓN REAL") + (tr("\nMotor: OBS integrado") if self.cfg["engine"] == "obs" else "")
        self.ask(tr("Vas a iniciar una emisión REAL en TikTok."), body, tr("INICIAR LIVE"), self.go_live, danger=True)

    # ------------------------------------------------------------ OBS
    def on_obs(self, *_):
        if getattr(self, "obs_room", None): return self.show_obs(self.obs_room)  # same room until finished
        if not self.refresh_session(): return self.info(tr("Sin sesión TikTok"), tr("Inicia sesión en tiktok.com con tu navegador y vuelve a intentarlo."))
        self.ask(tr("Datos para OBS"), tr("TikTok crea la sala del LIVE en este momento (igual que al pulsar Iniciar LIVE).\n\nTítulo: {title}\n\nLa clave es personal: no la compartas ni la enseñes en directo.", title=self.cfg['title'] or tr('(sin título)')),
                 tr("OBTENER DATOS"), self.fetch_obs)

    def fetch_obs(self):
        self.log("OBS_DATA_REQUESTED")
        def run():
            try: room = tiktok.create_room(self.log, self.cfg["title"]); GLib.idle_add(self.got_obs, room)
            except Exception as e: GLib.idle_add(lambda: self.info(tr("No se pudo obtener"), str(e)) and False)
        threading.Thread(target=run, daemon=True).start()

    def got_obs(self, room):
        self.obs_room = room; self.log("OBS_DATA=SHOWN"); self.show_obs(room); return False

    def show_obs(self, room):
        """Server + stream key for OBS (Ajustes → Emisión → Personalizado). Never logged; key hidden until peeked."""
        host, port, app, key = E.rtmp_parts(room["url"])
        server = f"rtmp://{host}{'' if port == 1935 else f':{port}'}/{app}/"
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        for title, value, secret, done in ((tr("Servidor"), server, False, tr("Servidor copiado")), (tr("Clave de retransmisión"), key, True, tr("Clave copiada"))):
            box.append(Gtk.Label(label=title, xalign=0, css_classes=["heading"]))
            line = Gtk.Box(spacing=6)
            entry = Gtk.PasswordEntry(show_peek_icon=True, hexpand=True) if secret else Gtk.Entry(hexpand=True)
            entry.set_text(value); entry.set_editable(False); line.append(entry)
            b = Gtk.Button(icon_name="edit-copy-symbolic", tooltip_text=tr("Copiar"))
            b.connect("clicked", lambda _b, v=value, t=done: (self.win.get_clipboard().set(v), self.toast(t)))
            line.append(b); box.append(line)
        box.append(Gtk.Label(label=tr("En OBS: Ajustes → Emisión → Servicio «Personalizado». Pulsa «Finalizar sala» al terminar."),
                             wrap=True, xalign=0, css_classes=["dim-label"]))
        d = Adw.AlertDialog(heading=tr("Datos para OBS"), extra_child=box)
        d.add_response("finish", tr("Finalizar sala")); d.add_response("close", tr("Cerrar"))
        d.set_response_appearance("finish", Adw.ResponseAppearance.DESTRUCTIVE); d.set_default_response("close"); d.set_close_response("close")
        def resp(d, r):
            if r == "finish":
                r_, self.obs_room = self.obs_room, None
                threading.Thread(target=tiktok.finish_room, args=(self.log, r_), daemon=True).start(); self.toast(tr("Sala de TikTok finalizada"))
        d.connect("response", resp); d.present(self.win)

    def toast(self, text):
        self.status.set_text(text)

    def go_live(self):
        self.log("LIVE_CONFIRMED_BY_USER"); self.log("\n".join(E.summary(self.cfg, self.cams, "LIVE_CONFIG").splitlines()))
        self.set_mode("connecting", tr("Obteniendo RTMP de TikTok…"))
        def fetch():  # network off the UI thread; /room/create/ is called exactly once here
            try: room = tiktok.create_room(self.log, self.cfg["title"]); GLib.idle_add(self.start_live, room)
            except Exception as e: GLib.idle_add(self.live_failed, str(e))
        threading.Thread(target=fetch, daemon=True).start()

    def start_live(self, room):
        if self.mode != "connecting":  # user pressed stop while TikTok was creating the room: close it
            self.log("LIVE_ABORTED_BEFORE_START"); self.room = room; self.finish_room(); return
        self.room = room; self.live_url = room["url"]; self.retries = 0; self.audio_recoveries = 0
        self.stop_engine(self.launch_obs if self.cfg["engine"] == "obs" else self.launch_live)
        if not room["user"]: self.log("CHAT=NO_USERNAME")

    # ------------------------------------------------------------ LIVE via integrated OBS
    def launch_obs(self):
        """Same scene as the app, written as an OBS profile/collection; OBS starts already streaming."""
        if self.mode != "connecting": return False
        err, cam = E.check_devices(self.cfg, self.cams); self.cam_now = cam
        if err: self.live_failed(err[1]); return False
        token = ""
        try: token = json.loads(E.ScreenPortal.TOKEN.read_text()).get("restore_token", "")  # OBS reuses the screen already chosen
        except Exception: pass
        cmd = OL.write_config(self.cfg, self.live_url, cam, self.portal.monitor if self.portal else True, token,
                              E.desktop_monitor() if self.cfg["desktop_audio"] else None)
        if self.portal: self.portal.close(); self.portal = None; self.portal_ready = False  # OBS opens its own capture
        self.obs_proc = OL.launch(cmd, self.log); self.set_mode("live", tr("Abriendo OBS…")); self.overlay.set_text(tr("Emitiendo con OBS"))
        self.overlay.set_visible(True); self.picture.set_paintable(None)
        started = {"v": False}; t0 = time.time()
        def watch():
            if self.obs_proc is None: return False
            if self.obs_proc.poll() is not None: self.obs_finished(); return False
            if not started["v"] and OL.streaming_started(t0):
                started["v"] = True; self.log("STREAMING=STARTED (OBS)"); r = self.room
                if r and r.get("user"): GLib.timeout_add_seconds(5, lambda: (self.room is r and self.chat.load(r["user"]), False)[1])
                if r: GLib.timeout_add_seconds(5, lambda: self.poll_viewers(r, lambda: self.room is r and self.mode == "live"))
                if r and r.get("title"): GLib.timeout_add_seconds(10, lambda: (self.room is r and self.check_title(r), False)[1])
            v = (self.room or {}).get("viewers")
            self.status.set_markup((tr("<span foreground='#e01b24'>●</span> EN DIRECTO CON OBS") if started["v"] else tr("OBS conectando con TikTok…"))
                                   + (tr(" · 👁 {viewers} espectadores", viewers=v) if v is not None else "") + tr(" · DETENER LIVE cierra OBS"))
            return True
        GLib.timeout_add_seconds(1, watch); return False

    def obs_finished(self):
        proc, self.obs_proc = getattr(self, "obs_proc", None), None
        if proc is None: return
        token = OL.scrub()  # blank the key; keep OBS's rotated portal token so the app doesn't ask again
        if token: E.ScreenPortal.TOKEN.write_text(json.dumps({"restore_token": token}))
        self.log("STREAMING=STOPPED (OBS cerrado)"); self.live_url = None; self.finish_room(); self.chat.stop_overlay()
        self.overlay.set_visible(False); self.set_mode("idle", tr("LIVE con OBS terminado"))
        if self.cfg["screen"]: self.pick_screen(forget=False)
        else: self.schedule_rebuild()

    def launch_live(self):
        if self.mode not in ("connecting", "live"): return False
        err, cam = E.check_devices(self.cfg, self.cams); self.cam_now = cam
        if err: self.live_failed(err[1]); return False
        rec = None
        if self.cfg["record_live"]:  # one file per (re)connection; fragmented MP4 stays playable up to a cut
            rec = E.recordings_dir() / time.strftime("live-%Y%m%d-%H%M%S.mp4"); self.log(f"RECORDING={rec.name}")
            self.last_rec = rec
        try:
            eng = E.Engine(self.cfg, "rtmp", self.log, self.portal if self.cfg["screen"] else None, cam, E.preview_sink(self.cfg), record=rec,
                           rtmp_url=self.live_url, on_error=self.live_error, on_eos=lambda: self.live_error(tr("EOS inesperado")))
        except Exception as e: self.live_failed(str(e)); return False
        self.eng = eng; self.attach(eng); self.overlay.set_visible(False)
        self.log("STREAMING=CONNECTING"); eng.start(); self.set_mode("live", tr("Conectando con TikTok…"))
        state = {"bytes": 0, "started": False, "silent": 0, "last": {}, "stalled": {}}
        def watch():
            if self.eng is not eng or self.mode != "live": return False
            if eng.bytes and not state["started"]:
                state["started"] = True; self.retries = 0; self.log("STREAMING=STARTED")
                user = (self.room or {}).get("user")
                if user and not self.room.get("chat"):  # once per room (not on reconnects); TikTok needs the stream first
                    self.room["chat"] = True; r = self.room
                    current = lambda: self.room is r and self.mode == "live"  # user may stop within these seconds
                    GLib.timeout_add_seconds(5, lambda: (current() and self.chat.load(user), False)[1])
                    if r.get("title"): GLib.timeout_add_seconds(10, lambda: (current() and self.check_title(r), False)[1])
                    GLib.timeout_add_seconds(5, lambda: self.poll_viewers(r, current))
            kbps = (eng.bytes - state["bytes"]) * 8 // 1000; state["bytes"] = eng.bytes
            warn = self.audio_watch(eng, state) if state["started"] else ""
            if warn is None: return False  # pipeline being rebuilt
            v = (self.room or {}).get("viewers")
            if state["started"]: self.status.set_markup(tr("<span foreground='#e01b24'>●</span> EN DIRECTO · {kbps} kbps enviados", kbps=kbps)
                                                       + (tr(" · 👁 {viewers} espectadores", viewers=v) if v is not None else "")
                                                       + (tr(" · ⚠ TikTok no muestra el título") if (self.room or {}).get("title_bad") else "")
                                                       + (f" · <span foreground='#e5a50a'>⚠ {warn}</span>" if warn else ""))
            return True
        GLib.timeout_add_seconds(1, watch)
        return False

    def live_error(self, err):
        self.eng = None
        if self.mode != "live": return
        self.log("STREAMING=ERROR")
        if self.retries < MAX_RETRIES and "screen_src" not in err and "cam_src" not in err and "mic_src" not in err:
            self.retries += 1; self.log(f"RECONNECT_ATTEMPT={self.retries}/{MAX_RETRIES}")
            self.status.set_text(tr("Conexión perdida · reintento {attempt}/{total} en 3 s…", attempt=self.retries, total=MAX_RETRIES))
            GLib.timeout_add_seconds(3, self.launch_live)
        else: self.live_failed(err)

    def check_title(self, room):
        def run():
            got = tiktok.room_title(self.log, room["room_id"]); ok = got == room["title"]
            self.log("TITLE=" + ("APPLIED" if ok else "NOT_APPLIED"))
            room["title_bad"] = not ok  # shown on the live status line
        threading.Thread(target=run, daemon=True).start()

    MAX_AUDIO_RECOVERIES = 3

    def audio_watch(self, eng, state):
        """Once per second while live. Returns a warning text ("" = fine), or None if it restarted the pipeline.
        Digital silence with the mic on (a real mic always has some noise) or a source that stops delivering for 6 s
        means the audio path is broken: restart the pipeline with the same RTMP URL (as a reconnect does)."""
        c = self.cfg; problems = []
        for key, wanted, name in (("MIC", c["microphone"], tr("micrófono")), ("DESKTOP_AUDIO", c["desktop_audio"], tr("audio del equipo"))):
            if not wanted: continue
            n = eng.counts.get(key, 0)
            state["stalled"][key] = state["stalled"].get(key, 0) + 1 if n == state["last"].get(key) else 0
            state["last"][key] = n
            if state["stalled"][key] >= 6: problems.append(tr("{source} sin datos", source=name))
        # Sound moved to another output (headphones switched on, output changed): follow it.
        state["tick"] = state.get("tick", 0) + 1
        if c["desktop_audio"] and eng.desktop_dev and state["tick"] % 3 == 0:
            now = E.desktop_monitor()
            state["moved"] = state.get("moved", 0) + 1 if now and now != eng.desktop_dev else 0
            if state["moved"] >= 2:  # same answer twice (~6 s): not a blip
                self.log(f"DESKTOP_AUDIO_MOVED {eng.desktop_dev} -> {now}")
                self.status.set_text(tr("Audio del equipo cambió de salida · ajustando…")); self.stop_engine(self.launch_live); return None
        peak = eng.audio_peak
        state["silent"] = state["silent"] + 1 if peak is not None and peak < -120 else 0
        if state["silent"] >= 10 and not c["microphone"]:  # desktop-only silence can be legitimate: warn, don't restart
            if not state.get("quiet_logged"): self.log("AUDIO=SILENT (solo audio del equipo)"); state["quiet_logged"] = True
            return tr("sin sonido: no suena nada en la salida capturada")
        state["quiet_logged"] = state["silent"] >= 10 and state.get("quiet_logged", False)
        if c["microphone"] and state["silent"] >= 8: problems.append(tr("sin sonido (silencio digital)"))
        if not problems:
            if state.get("warned"): self.log("AUDIO=OK"); state["warned"] = False
            return ""
        if not state.get("warned"): self.log("AUDIO=FAIL " + ", ".join(problems)); state["warned"] = True
        if self.audio_recoveries < self.MAX_AUDIO_RECOVERIES:
            self.audio_recoveries += 1
            self.log(f"AUDIO_RECOVERY={self.audio_recoveries}/{self.MAX_AUDIO_RECOVERIES} reinicio de la cadena")
            self.status.set_text(tr("⚠ Audio perdido ({problems}) · recuperando {attempt}/{total}…", problems=', '.join(problems), attempt=self.audio_recoveries, total=self.MAX_AUDIO_RECOVERIES))
            self.stop_engine(self.launch_live); return None
        return "AUDIO: " + ", ".join(problems) + tr(" (revisa micrófono/salida de audio)")

    STATS = E.CFG / "live-stats.json"  # read by the chat overlay process

    def poll_viewers(self, room, current):
        """Official viewer count (room/info user_count) every 15 s; the web chat column only counts itself for the host."""
        if not current(): self.STATS.unlink(missing_ok=True); return False
        def run():
            n = tiktok.room_info(lambda *_: None, room["room_id"]).get("user_count")  # quiet: no log line every 15 s
            if n is not None:
                room["viewers"] = n; self.STATS.write_text(json.dumps({"viewers": n}))
        threading.Thread(target=run, daemon=True).start()
        GLib.timeout_add_seconds(15, lambda: self.poll_viewers(room, current)); return False

    def finish_room(self):
        """Close the TikTok room now (off the UI thread). Without it TikTok keeps it 'EN VIVO' until a timeout."""
        room, self.room = self.room, None; self.STATS.unlink(missing_ok=True)
        if room: threading.Thread(target=tiktok.finish_room, args=(self.log, room), daemon=True).start()

    def live_failed(self, err):
        self.log("STREAMING=FAILED"); self.live_url = None; self.finish_room(); self.chat.stop_overlay()
        self.set_mode("idle", tr("✖ LIVE no iniciado / detenido por error")); self.info(tr("Error en LIVE"), err); self.schedule_rebuild()

    def on_stop(self, *_):
        if self.mode not in ("connecting", "live"): return
        if getattr(self, "obs_proc", None):  # OBS stops the stream and finalizes its recording on SIGINT
            self.set_mode("stopping", tr("Cerrando OBS…")); proc = self.obs_proc
            threading.Thread(target=lambda: (OL.stop(proc), GLib.idle_add(self.obs_finished)), daemon=True).start(); return
        self.set_mode("stopping", tr("Deteniendo LIVE…"))
        def done():
            self.log("STREAMING=STOPPED"); self.live_url = None; self.finish_room(); self.chat.stop_overlay()
            rec = getattr(self, "last_rec", None); self.last_rec = None
            self.set_mode("idle", tr("LIVE detenido") + (tr(" · grabado en {path}", path=esc(rec)) if rec and rec.exists() else "")); self.schedule_rebuild()
        self.stop_engine(done)

    def on_close(self, *_):
        if self.mode == "live": self.log("STREAMING=STOPPED reason=window_closed")
        def bye():
            if self.room: tiktok.finish_room(self.log, self.room); self.room = None  # synchronous: the app is exiting
            self.chat.stop_overlay()
            if self.portal: self.portal.close()
            self.win.destroy()
        self.mode = "closing"
        if getattr(self, "obs_proc", None): OL.stop(self.obs_proc); OL.scrub(); self.obs_proc = None
        if self.eng: self.stop_engine(bye); return True
        bye(); return False


Gtk.Window.set_default_icon_name("tiktok-live-native")
if (E.HERE / "packaging/icons").is_dir():  # running from source; the AppImage ships them in its hicolor theme
    Gtk.IconTheme.get_for_display(Gdk.Display.get_default()).add_search_path(str(E.HERE / "packaging/icons"))
app = Adw.Application(application_id="io.github.tiktok_live_native")
app.connect("activate", lambda a: Win(a))
sys.exit(app.run(None))
