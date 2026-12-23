#!/usr/bin/env python
"""
wx.App for the PVA adviewer.
"""

import logging
import sys
from contextlib import suppress
from importlib.resources import files
from pathlib import Path
from typing import Optional

import wx
from wxutils import ColorTheme, FlatMenuBar, FlatMessageDialog

from epicsapps.utils import get_configfolder, read_recents_file, write_recents_file
from epicsapps.areadetector.ad_viewer_controller import ADViewerController
from epicsapps.areadetector.ad_config import ADConfig, CONFFILE as AD_CONFFILE
from epicsapps.areadetector.backend import PVABackend, CABackend
from epicsapps.areadetector.ad_viewer_view import ADViewerView
from epicsapps.areadetector.connect_dialog import ConnectResponse, PVAConnectDialog
from epicsapps.areadetector.image_loader_model import ImageLoaderModel
from epicsapps.areadetector.pva_config import PVAConfig, RECENT_PREFIXES_FILE, RECENT_CONFIGS_FILE
from epicsapps.areadetector.theme import AppTheme

__all__ = ["AreaDetectorFrame", "AreaDetectorApp", "run_adviewer"]

_log = logging.getLogger(__name__)

_DEFAULT_PVA_SUFFIX = "Pva1:Image"


def _build_pva_pv(prefix: str, pva_suffix: str = _DEFAULT_PVA_SUFFIX) -> str:
    """Combine detector prefix and PVA suffix into a full PV name."""
    if not prefix.endswith(":"):
        prefix = prefix + ":"
    return prefix + pva_suffix


class AreaDetectorFrame(wx.Frame):
    """Top-level frame that hosts the ADViewerView panel."""

    def __init__(
        self,
        pv_name: str = "",
        config: "ADConfig | PVAConfig | None" = None,
        protocol: str = "pva",
        prefix: str = "",
    ) -> None:
        cfg = config.config if config is not None else {}
        title = cfg.get("title") or "AD Viewer"
        super().__init__(None, title=title, size=(1200, 800),
                         style=wx.DEFAULT_FRAME_STYLE | wx.CLIP_CHILDREN)
        _set_frame_icon(self)

        self._current_protocol: str = protocol
        self._current_prefix: str = prefix
        self._pva_suffix: str = cfg.get("pva_suffix") or _DEFAULT_PVA_SUFFIX
        self._current_identifier: str = pv_name
        self._free_run_time: float = float(cfg.get("free_run_time") or 0.5)
        self._show_free_run: bool = bool(cfg.get("show_free_run", False))
        self._cam_suffix: str = cfg.get("ca_cam_suffix") or "cam1:"
        self._image_suffix: str = cfg.get("ca_image_suffix") or "image1:"
        self._filesaver_suffix: str = cfg.get("filesaver") or "TIFF1:"

        if protocol == "ca":
            cam_suffix   = cfg.get("ca_cam_suffix")   or "cam1:"
            image_suffix = cfg.get("ca_image_suffix") or "image1:"
            backend: "PVABackend | CABackend" = CABackend(cam_suffix=cam_suffix, image_suffix=image_suffix)
            if cfg.get("use_filesaver"):
                fsaver = cfg.get("filesaver") or "TIFF1:"
                backend.configure_filesaver(prefix, fsaver)
        else:
            backend = PVABackend()
            if prefix:
                backend.set_acquire_prefix(prefix, self._cam_suffix)

        self._image_loader = ImageLoaderModel()
        self._view = ADViewerView(self)
        self._controller = ADViewerController(
            backend=backend,
            image_loader=self._image_loader,
            view=self._view,
        )
        self._view.bind_frame_shape_changed(self._on_frame_shape_changed)

        self._menu_check_integration = None
        self._menu_check_controls = None
        self._menu_check_fps = None
        self._menu_switch_proto = None
        self._menu_free_run     = None
        self._menu_save_file    = None
        flat_menubar = self._build_menu()

        sizer = wx.BoxSizer(wx.VERTICAL)
        if flat_menubar is not None:
            sizer.Add(flat_menubar, 0, wx.EXPAND)

        self._side_panel = self._build_side_panel()
        content = wx.BoxSizer(wx.HORIZONTAL)
        content.Add(self._side_panel, 0, wx.EXPAND)
        content.Add(self._view, 1, wx.EXPAND)
        sizer.Add(content, 1, wx.EXPAND)

        self._thumbnail_panel = None
        if cfg.get("show_thumbnail"):
            self._build_thumbnail(int(cfg.get("thumbnail_size") or 100))
            if self._thumbnail_panel is not None:
                sizer.Add(self._thumbnail_panel, 0, wx.ALIGN_LEFT)

        self.SetSizer(sizer)
        self.SetBackgroundColour(wx.BLACK)
        self.Bind(wx.EVT_CLOSE, self._on_close)
        self.Show()

        self._current_pv_name = pv_name
        self._apply_config(cfg)
        self._view.set_protocol_label(protocol)

        scandb_inst = cfg.get("scandb_instrument")
        if scandb_inst:
            self._build_scandb_selector(scandb_inst)

        if pv_name:
            self._controller.subscribe(pv_name)

    def _build_menu(self) -> "FlatMenuBar | None":
        """Build the menu bar. Returns a FlatMeuBar to add to the sizer, or None on macOS (native menubar used)."""
        if sys.platform == "darwin":
            menubar = wx.MenuBar()
            file_menu = wx.Menu()
            load_item = file_menu.Append(wx.ID_ANY, "Load Config File…\tCtrl+O")
            save_item = file_menu.Append(wx.ID_ANY, "Save Image…\tCtrl+S")
            copy_item = file_menu.Append(wx.ID_ANY, "Copy Image\tCtrl+C")
            file_menu.AppendSeparator()
            self._menu_save_file = file_menu.Append(wx.ID_ANY, "Save to Detector\tCtrl+W")
            self._menu_save_file.Enable(self._current_protocol == "ca")
            file_menu.AppendSeparator()
            save_cfg_item = file_menu.Append(wx.ID_ANY, "Save Config\tCtrl+E")
            file_menu.AppendSeparator()
            exit_item = file_menu.Append(wx.ID_ANY, "E&xit\tCtrl+Q")
            menubar.Append(file_menu, "&File")

            view_menu = wx.Menu()
            self._menu_check_integration = view_menu.AppendCheckItem(wx.ID_ANY, "Show Integration Plot\tCtrl+I")
            self._menu_check_integration.Check(True)
            self._menu_check_controls = view_menu.AppendCheckItem(wx.ID_ANY, "Show PV Controls\tCtrl+K")
            self._menu_check_controls.Check(True)
            self._menu_check_fps = view_menu.AppendCheckItem(wx.ID_ANY, "Show FPS\tCtrl+Y")
            self._menu_check_fps.Check(False)
            menubar.Append(view_menu, "&View")

            proto_menu = wx.Menu()
            other = "CA" if self._current_protocol == "pva" else "PVA"
            self._menu_switch_proto = proto_menu.Append(wx.ID_ANY, f"Switch to {other}\tCtrl+P")
            menubar.Append(proto_menu, "&Protocol")

            options_menu = wx.Menu()
            rot_item   = options_menu.Append(wx.ID_ANY, "Rotate CCW\tCtrl+R")
            flip_ud_item = options_menu.Append(wx.ID_ANY, "Flip Up/Down\tCtrl+T")
            flip_lr_item = options_menu.Append(wx.ID_ANY, "Flip Left/Right\tCtrl+G")
            options_menu.AppendSeparator()
            reset_item = options_menu.Append(wx.ID_ANY, "Reset Rotations")
            menubar.Append(options_menu, "&Options")

            acquire_menu = wx.Menu()
            self._menu_free_run = acquire_menu.Append(wx.ID_ANY, "Free Run")
            menubar.Append(acquire_menu, "&Acquire")

            help_menu = wx.Menu()
            about_item = help_menu.Append(wx.ID_ANY, "About")
            menubar.Append(help_menu, "&Help")

            self.SetMenuBar(menubar)
            self.Bind(wx.EVT_MENU, lambda _e: self._on_load_config(), load_item)
            self.Bind(wx.EVT_MENU, lambda _e: self._on_save_image(), save_item)
            self.Bind(wx.EVT_MENU, lambda _e: self._on_copy_image(), copy_item)
            self.Bind(wx.EVT_MENU, lambda _e: self._controller.save_to_detector(), self._menu_save_file)
            self.Bind(wx.EVT_MENU, lambda _e: self._on_save_config(), save_cfg_item)
            self.Bind(wx.EVT_MENU, lambda _e: self.Close(), exit_item)
            self.Bind(wx.EVT_MENU, lambda _e: self._on_toggle_integration_plot(), self._menu_check_integration)
            self.Bind(wx.EVT_MENU, lambda _e: self._on_toggle_pv_controls(), self._menu_check_controls)
            self.Bind(wx.EVT_MENU, lambda _e: self._on_toggle_fps(), self._menu_check_fps)
            self.Bind(wx.EVT_MENU, lambda _e: self._on_switch_protocol(), self._menu_switch_proto)
            self.Bind(wx.EVT_MENU, lambda _e: self._on_rotate_ccw(), rot_item)
            self.Bind(wx.EVT_MENU, lambda _e: self._on_flip_ud(), flip_ud_item)
            self.Bind(wx.EVT_MENU, lambda _e: self._on_flip_lr(), flip_lr_item)
            self.Bind(wx.EVT_MENU, lambda _e: self._on_reset_transforms(), reset_item)
            self.Bind(wx.EVT_MENU, lambda _e: self._controller.start_free_run(self._free_run_time), self._menu_free_run)
            self.Bind(wx.EVT_MENU, lambda _e: self._on_about(), about_item)
            return None

        bar = FlatMenuBar(self)
        bar.AppendMenu(
            title="File",
            items=["Load Config File…", "Save Image…", "Copy Image", "Save to Detector",
                   "Save Config", "Exit"],
            shortcuts=["Ctrl+O", "Ctrl+S", "Ctrl+C", "Ctrl+W", "Ctrl+E", "Ctrl+Q"],
            callbacks=[self._on_load_config, self._on_save_image, self._on_copy_image,
                       self._controller.save_to_detector, self._on_save_config,
                       lambda: self.Close()],
        )
        bar.AppendMenu(
            title="View",
            items=["Toggle Integration Plot", "Toggle PV Controls", "Toggle FPS"],
            shortcuts=["Ctrl+I", "Ctrl+K", "Ctrl+Y"],
            callbacks=[self._on_toggle_integration_plot, self._on_toggle_pv_controls, self._on_toggle_fps],
        )
        bar.AppendMenu(
            title="Protocol",
            items=["Switch Protocol"],
            shortcuts=["Ctrl+P"],
            callbacks=[self._on_switch_protocol],
        )
        bar.AppendMenu(
            title="Options",
            items=["Rotate CCW", "Flip Up/Down", "Flip Left/Right", "Reset Rotations"],
            shortcuts=["Ctrl+R", "Ctrl+T", "Ctrl+G", ""],
            callbacks=[self._on_rotate_ccw, self._on_flip_ud, self._on_flip_lr,
                       self._on_reset_transforms],
        )
        bar.AppendMenu(
            title="Acquire",
            items=["Free Run"],
            shortcuts=[""],
            callbacks=[lambda: self._controller.start_free_run(self._free_run_time)],
        )
        bar.AppendMenu(
            title="Help",
            items=["About"],
            shortcuts=[""],
            callbacks=[self._on_about],
        )
        # FlatMenuBar shows shortcut hints but doesn't bind keys — wire via accelerator table
        _load_id     = wx.NewIdRef()
        _save_id     = wx.NewIdRef()
        _copy_id     = wx.NewIdRef()
        _save_det_id = wx.NewIdRef()
        _save_cfg_id = wx.NewIdRef()
        _exit_id     = wx.NewIdRef()
        _toggle_id   = wx.NewIdRef()
        _controls_id = wx.NewIdRef()
        _fps_id      = wx.NewIdRef()
        _proto_id    = wx.NewIdRef()
        _rot_id      = wx.NewIdRef()
        _flip_ud_id  = wx.NewIdRef()
        _flip_lr_id  = wx.NewIdRef()
        self.Bind(wx.EVT_MENU, lambda _e: self._on_load_config(), _load_id)
        self.Bind(wx.EVT_MENU, lambda _e: self._on_save_image(), _save_id)
        self.Bind(wx.EVT_MENU, lambda _e: self._on_copy_image(), _copy_id)
        self.Bind(wx.EVT_MENU, lambda _e: self._controller.save_to_detector(), _save_det_id)
        self.Bind(wx.EVT_MENU, lambda _e: self._on_save_config(), _save_cfg_id)
        self.Bind(wx.EVT_MENU, lambda _e: self.Close(), _exit_id)
        self.Bind(wx.EVT_MENU, lambda _e: self._on_toggle_integration_plot(), _toggle_id)
        self.Bind(wx.EVT_MENU, lambda _e: self._on_toggle_pv_controls(), _controls_id)
        self.Bind(wx.EVT_MENU, lambda _e: self._on_toggle_fps(), _fps_id)
        self.Bind(wx.EVT_MENU, lambda _e: self._on_switch_protocol(), _proto_id)
        self.Bind(wx.EVT_MENU, lambda _e: self._on_rotate_ccw(), _rot_id)
        self.Bind(wx.EVT_MENU, lambda _e: self._on_flip_ud(), _flip_ud_id)
        self.Bind(wx.EVT_MENU, lambda _e: self._on_flip_lr(), _flip_lr_id)
        self.SetAcceleratorTable(wx.AcceleratorTable([
            wx.AcceleratorEntry(wx.ACCEL_CTRL, ord('O'), _load_id),
            wx.AcceleratorEntry(wx.ACCEL_CTRL, ord('S'), _save_id),
            wx.AcceleratorEntry(wx.ACCEL_CTRL, ord('C'), _copy_id),
            wx.AcceleratorEntry(wx.ACCEL_CTRL, ord('W'), _save_det_id),
            wx.AcceleratorEntry(wx.ACCEL_CTRL, ord('E'), _save_cfg_id),
            wx.AcceleratorEntry(wx.ACCEL_CTRL, ord('Q'), _exit_id),
            wx.AcceleratorEntry(wx.ACCEL_CTRL, ord('I'), _toggle_id),
            wx.AcceleratorEntry(wx.ACCEL_CTRL, ord('K'), _controls_id),
            wx.AcceleratorEntry(wx.ACCEL_CTRL, ord('Y'), _fps_id),
            wx.AcceleratorEntry(wx.ACCEL_CTRL, ord('P'), _proto_id),
            wx.AcceleratorEntry(wx.ACCEL_CTRL, ord('R'), _rot_id),
            wx.AcceleratorEntry(wx.ACCEL_CTRL, ord('T'), _flip_ud_id),
            wx.AcceleratorEntry(wx.ACCEL_CTRL, ord('G'), _flip_lr_id),
        ]))
        return bar

    def _build_side_panel(self) -> wx.ScrolledWindow:
        from wxmplot.colors import get_colormap_names
        from wxutils import FlatButton, FlatCheckBox, FlatCombo, FlatLabel, FlatTextCtrl
        from epicsapps.areadetector.theme import AppTheme, get_theme

        t = get_theme()
        panel = wx.ScrolledWindow(self, style=wx.VSCROLL)
        panel.SetScrollRate(0, 10)
        panel.SetBackgroundColour(t.background)
        panel.SetMinSize((200, -1))

        sizer = wx.BoxSizer(wx.VERTICAL)
        _pad = 6

        def _sep():
            line = wx.Panel(panel, size=(-1, 1))
            line.SetBackgroundColour(wx.Colour(
                t.foreground.Red() // 4,
                t.foreground.Green() // 4,
                t.foreground.Blue() // 4,
            ))
            return line

        def _lbl(text, bold=False):
            font = AppTheme.scaled_font(10, weight=wx.FONTWEIGHT_BOLD if bold else wx.FONTWEIGHT_NORMAL)
            w = FlatLabel(panel, label=text, font=font)
            w.SetForegroundColour(t.foreground)
            return w

        # --- detector info ---
        self._side_prefix_label = _lbl(self._current_prefix or "", bold=True)
        self._side_size_label = _lbl("")
        sizer.Add(self._side_prefix_label, 0, wx.EXPAND | wx.LEFT | wx.TOP, _pad)
        sizer.Add(self._side_size_label, 0, wx.EXPAND | wx.LEFT | wx.BOTTOM, _pad // 2)
        sizer.Add(_sep(), 0, wx.EXPAND | wx.LEFT | wx.RIGHT, _pad)

        # --- protocol + switch ---
        proto_row = wx.BoxSizer(wx.HORIZONTAL)
        self._side_proto_label = _lbl(self._current_protocol.upper(), bold=True)
        self._side_switch_btn = FlatButton(panel, label="Switch", font=AppTheme.btn_font())
        self._side_switch_btn.Bind(wx.EVT_BUTTON, lambda _: self._on_switch_protocol())
        proto_row.Add(self._side_proto_label, 1, wx.ALIGN_CENTER_VERTICAL | wx.LEFT, _pad)
        proto_row.Add(self._side_switch_btn, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, _pad)
        sizer.Add(proto_row, 0, wx.EXPAND | wx.TOP | wx.BOTTOM, _pad // 2)
        sizer.Add(_sep(), 0, wx.EXPAND | wx.LEFT | wx.RIGHT, _pad)

        # --- start / stop ---
        acq_row = wx.BoxSizer(wx.HORIZONTAL)
        self._side_start_btn = FlatButton(panel, label="Start", font=AppTheme.btn_font())
        self._side_stop_btn = FlatButton(panel, label="Stop", font=AppTheme.btn_font())
        self._side_start_btn.Bind(wx.EVT_BUTTON, lambda _: self._controller.start_acquire())
        self._side_stop_btn.Bind(wx.EVT_BUTTON, lambda _: self._controller.stop_acquire())
        acq_row.Add(self._side_start_btn, 1, wx.EXPAND | wx.LEFT, _pad)
        acq_row.Add(self._side_stop_btn, 1, wx.EXPAND | wx.LEFT | wx.RIGHT, 4)
        sizer.Add(acq_row, 0, wx.EXPAND | wx.TOP | wx.BOTTOM, _pad // 2)

        # --- free run + time ---
        self._side_free_btn = None
        self._side_free_time = None
        if self._show_free_run:
            free_row = wx.BoxSizer(wx.HORIZONTAL)
            self._side_free_btn = FlatButton(panel, label="Free Run", font=AppTheme.btn_font())
            self._side_free_btn.Bind(wx.EVT_BUTTON, lambda _: self._on_side_free_run())
            self._side_free_time = FlatTextCtrl(
                panel, value=f"{self._free_run_time:.3g}",
                size=wx.Size(42, AppTheme.btn_h),
            )
            free_row.Add(self._side_free_btn, 1, wx.EXPAND | wx.LEFT, _pad)
            free_row.Add(self._side_free_time, 0, wx.ALIGN_CENTER_VERTICAL | wx.LEFT, 4)
            free_row.Add(_lbl("s"), 0, wx.ALIGN_CENTER_VERTICAL | wx.LEFT | wx.RIGHT, 4)
            sizer.Add(free_row, 0, wx.EXPAND | wx.BOTTOM, _pad // 2)
        sizer.Add(_sep(), 0, wx.EXPAND | wx.LEFT | wx.RIGHT, _pad)

        # --- colormap ---
        sizer.Add(_lbl("Colormap"), 0, wx.EXPAND | wx.LEFT | wx.TOP, _pad)
        _all_cmaps = get_colormap_names()
        _base_cmaps = [n for n in _all_cmaps if not n.endswith("_r")]
        self._side_cmap_names = _base_cmaps
        cur_cmap = getattr(self._view, "_current_colormap", "grays")
        _is_reversed = cur_cmap.endswith("_r")
        _base_name = cur_cmap[:-2] if _is_reversed else cur_cmap
        self._side_cmap_choice = FlatCombo(panel, choices=_base_cmaps)
        if _base_name in _base_cmaps:
            self._side_cmap_choice.SetSelection(_base_cmaps.index(_base_name))
        self._side_cmap_choice.Bind(wx.EVT_CHOICE, lambda _: self._on_side_colormap())
        sizer.Add(self._side_cmap_choice, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.TOP, _pad)

        self._side_cmap_reverse_cb = FlatCheckBox(panel, label="Reverse", value=_is_reversed)
        self._side_cmap_reverse_cb.SetAction(lambda _: self._on_side_colormap())
        sizer.Add(self._side_cmap_reverse_cb, 0, wx.EXPAND | wx.LEFT | wx.TOP, _pad)
        sizer.Add(_sep(), 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.TOP, _pad)

        # --- contrast (percentile clip) ---
        sizer.Add(_lbl("Contrast %"), 0, wx.EXPAND | wx.LEFT | wx.TOP, _pad)
        _contrast_opts = ["None", "0.001", "0.01", "0.1", "1.0", "2.0", "5.0", "10.0"]
        self._side_contrast_choice = FlatCombo(panel, choices=_contrast_opts)
        self._side_contrast_choice.SetSelection(0)
        self._side_contrast_choice.Bind(wx.EVT_CHOICE, lambda _: self._on_side_contrast())
        sizer.Add(self._side_contrast_choice, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.TOP, _pad)

        # --- PV controls (populated later by _set_side_pv_controls) ---
        sizer.Add(_sep(), 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.TOP, _pad)
        self._side_pv_panel: "wx.Window | None" = None
        self._side_sizer = sizer

        panel.SetSizer(sizer)
        return panel

    def _set_side_pv_controls(
        self,
        prefix: str,
        controls: list,
        default_width: int = 140,
        default_fontsize: int = 12,
        columns: int = 1,
    ) -> None:
        import threading
        from epics import get_pv, poll

        def _preconnect() -> None:
            for entry in controls:
                pvname = entry[1]
                use_prefix = entry[2]
                rsuff = entry[4] if len(entry) > 4 else False
                if use_prefix:
                    pvname = prefix + pvname
                get_pv(pvname)
                if rsuff:
                    get_pv(pvname + rsuff)
            poll(0.1)
            wx.CallAfter(self._add_side_pv_panel, prefix, controls, default_width, default_fontsize, columns)

        threading.Thread(target=_preconnect, daemon=True).start()

    def _add_side_pv_panel(
        self,
        prefix: str,
        controls: list,
        default_width: int,
        default_fontsize: int,
        columns: int,
    ) -> None:
        from epicsapps.areadetector.pv_panel import PVControlPanel
        if self._side_pv_panel is not None:
            self._side_sizer.Detach(self._side_pv_panel)
            self._side_pv_panel.Destroy()
            self._side_pv_panel = None
        self._side_pv_panel = PVControlPanel(
            self._side_panel, prefix, controls,
            default_width=default_width,
            default_fontsize=default_fontsize,
            columns=columns,
        )
        self._side_sizer.Add(self._side_pv_panel, 0, wx.EXPAND | wx.ALL, 4)
        self._side_panel.Layout()
        self._side_panel.FitInside()

    def _on_frame_shape_changed(self, w: int, h: int) -> None:
        if hasattr(self, "_side_size_label"):
            self._side_size_label.SetLabel(f"{w} × {h}")

    def _on_side_colormap(self) -> None:
        sel = self._side_cmap_choice.GetStringSelection()
        if not sel:
            return
        name = (sel + "_r") if self._side_cmap_reverse_cb.GetValue() else sel
        self._view._apply_colormap(name)

    def _on_side_contrast(self) -> None:
        sel = self._side_contrast_choice.GetStringSelection()
        if sel == "None":
            self._view._apply_percentile_level(None)
        else:
            try:
                self._view._apply_percentile_level(float(sel))
            except ValueError:
                pass

    def _on_side_free_run(self) -> None:
        if self._side_free_time is None:
            return
        try:
            t = float(self._side_free_time.GetValue())
        except ValueError:
            t = self._free_run_time
        self._free_run_time = t
        self._controller.start_free_run(t)

    def _update_side_protocol(self, protocol: str) -> None:
        if hasattr(self, "_side_proto_label"):
            self._side_proto_label.SetLabel(protocol.upper())

    def _apply_config(self, cfg: dict) -> None:
        show_plot = bool(cfg.get("show_integration_plot", True))
        if self._menu_check_integration is not None:
            self._menu_check_integration.Check(show_plot)
        self._view.set_integration_plot_visible(show_plot)

        show_controls = bool(cfg.get("show_pv_controls", True))
        if self._menu_check_controls is not None:
            self._menu_check_controls.Check(show_controls)
        self._view.set_pv_controls_visible(show_controls)

        pixel_size = cfg.get("pixel_size")
        if pixel_size is not None:
            try:
                self._view._apply_pixel_size(float(pixel_size))
            except (ValueError, TypeError):
                pass

        colormap = cfg.get("colormap")
        if colormap:
            try:
                self._view._apply_colormap(colormap)
            except Exception:
                pass

        poni_file = cfg.get("poni_file")
        if poni_file:
            path = Path(poni_file)
            if path.exists():
                wx.CallAfter(self._controller._on_load_poni, path)

        rot     = int(cfg.get("default_rotation") or 0)
        flip_ud = bool(cfg.get("flip_ud") or False)
        flip_lr = bool(cfg.get("flip_lr") or False)
        if rot or flip_ud or flip_lr:
            self._controller.set_transforms(rot90=rot, flip_ud=flip_ud, flip_lr=flip_lr)

        prefix = cfg.get("prefix", "")
        controls = cfg.get("epics_controls") or []
        if prefix and controls:
            default_width = int(cfg.get("control_width") or 140)
            default_fontsize = int(cfg.get("control_fontsize") or 12)
            columns = max(1, int(cfg.get("control_columns") or 1))
            self._set_side_pv_controls(prefix, controls, default_width, default_fontsize, columns)

    def _on_save_image(self) -> None:
        wildcard = "PNG files (*.png)|*.png|TIFF files (*.tiff;*.tif)|*.tiff;*.tif"
        with wx.FileDialog(
            self,
            "Save image",
            wildcard=wildcard,
            style=wx.FD_SAVE | wx.FD_OVERWRITE_PROMPT,
            defaultFile="adviewer_capture.png",
        ) as dlg:
            if dlg.ShowModal() != wx.ID_OK:
                return
            path = Path(dlg.GetPath())

        ext = path.suffix.lower()
        if ext in (".tiff", ".tif"):
            bmp_type = wx.BITMAP_TYPE_TIFF
        else:
            if path.suffix == "":
                path = path.with_suffix(".png")
            bmp_type = wx.BITMAP_TYPE_PNG

        bmp = self._view.capture()
        if not bmp.SaveFile(str(path), bmp_type):
            FlatMessageDialog(self, f"Failed to save image to:\n{path}", "Save Error").ShowModal()

    def _on_copy_image(self) -> None:
        bmp = self._view.capture()
        if wx.TheClipboard.Open():
            wx.TheClipboard.SetData(wx.BitmapDataObject(bmp))
            wx.TheClipboard.Close()

    def _on_load_config(self) -> None:
        with wx.FileDialog(
            self,
            "Load AD Viewer config file",
            wildcard="YAML files (*.yaml)|*.yaml|All files (*.*)|*.*",
            style=wx.FD_OPEN | wx.FD_FILE_MUST_EXIST,
        ) as dlg:
            if dlg.ShowModal() != wx.ID_OK:
                return
            config_file = dlg.GetPath()

        config = ADConfig(config_file)
        cfg = config.config

        prefix = cfg.get("prefix", "")
        pva_suffix = cfg.get("pva_suffix") or _DEFAULT_PVA_SUFFIX
        new_pv_name = _build_pva_pv(prefix, pva_suffix) if prefix else ""

        title = cfg.get("title") or "AD Viewer"
        self.SetTitle(title)

        self._current_prefix = prefix
        self._pva_suffix = pva_suffix
        self._apply_config(cfg)

        if new_pv_name and new_pv_name != self._current_identifier:
            self._controller.unsubscribe()
            self._controller.subscribe(new_pv_name)
            self._current_identifier = new_pv_name
            self._current_pv_name = new_pv_name

    def _on_toggle_integration_plot(self) -> None:
        if self._menu_check_integration is not None:
            visible = self._menu_check_integration.IsChecked()
        else:
            visible = not self._view._integration_plot_visible
        self._view.set_integration_plot_visible(visible)

    def _on_toggle_pv_controls(self) -> None:
        if self._menu_check_controls is not None:
            visible = self._menu_check_controls.IsChecked()
        else:
            visible = not self._view._pv_controls_visible
        self._view.set_pv_controls_visible(visible)

    def _on_toggle_fps(self) -> None:
        if self._menu_check_fps is not None:
            visible = self._menu_check_fps.IsChecked()
        else:
            visible = not self._view._show_fps
        self._view.set_fps_visible(visible)

    def _on_rotate_ccw(self) -> None:
        c = self._controller
        new_rot = ((c._rot90 + 1) % 4) * 90
        c._on_rotation_changed(new_rot, c._flip_ud, c._flip_lr)

    def _on_flip_ud(self) -> None:
        c = self._controller
        c._on_rotation_changed(c._rot90 * 90, not c._flip_ud, c._flip_lr)

    def _on_flip_lr(self) -> None:
        c = self._controller
        c._on_rotation_changed(c._rot90 * 90, c._flip_ud, not c._flip_lr)

    def _on_reset_transforms(self) -> None:
        self._controller._on_rotation_changed(0, False, False)

    def _on_save_config(self) -> None:
        with wx.FileDialog(
            self,
            "Save AD Viewer config",
            wildcard="YAML files (*.yaml)|*.yaml|All files (*.*)|*.*",
            style=wx.FD_SAVE | wx.FD_OVERWRITE_PROMPT,
            defaultFile="areadetector.yaml",
        ) as dlg:
            if dlg.ShowModal() != wx.ID_OK:
                return
            path = dlg.GetPath()
        from epicsapps.areadetector.ad_config import ADConfig
        cfg = ADConfig()
        cfg.config["prefix"] = self._current_prefix
        cfg.config["protocol"] = self._current_protocol
        cfg.write(path)
        _log.info(f"AreaDetectorFrame: config saved to {path}")

    def _on_about(self) -> None:
        FlatMessageDialog(
            self,
            "AD Viewer\nUnified pvAccess + Channel Access areaDetector viewer.",
            "About AD Viewer",
        ).ShowModal()

    def _on_switch_protocol(self) -> None:
        new_protocol = "ca" if self._current_protocol == "pva" else "pva"
        if new_protocol == "pva":
            new_identifier = _build_pva_pv(self._current_prefix, self._pva_suffix)
        else:
            new_identifier = self._current_prefix
        self._current_protocol = new_protocol
        self._current_identifier = new_identifier
        self._controller.switch_backend(
            new_protocol,
            new_identifier,
            cam_suffix=self._cam_suffix,
            image_suffix=self._image_suffix,
        )
        if new_protocol == "pva" and self._current_prefix:
            self._controller._backend.set_acquire_prefix(self._current_prefix, self._cam_suffix)
        elif new_protocol == "ca" and self._current_prefix:
            self._controller.configure_filesaver(self._current_prefix, self._filesaver_suffix)
        self._view.set_protocol_label(new_protocol)
        self._update_side_protocol(new_protocol)
        if self._menu_switch_proto is not None:
            other = "CA" if new_protocol == "pva" else "PVA"
            self._menu_switch_proto.SetItemLabel(f"Switch to {other}\tCtrl+P")
        if self._menu_save_file is not None:
            self._menu_save_file.Enable(new_protocol == "ca")
        _log.info(f"AreaDetectorFrame: switched to {new_protocol.upper()}, identifier={new_identifier}")

    def _build_thumbnail(self, thumb_size: int) -> None:
        if self._current_protocol == "ca":
            from epicsapps.areadetector.imagepanel import ThumbNailImagePanel
            self._thumbnail_panel = ThumbNailImagePanel(
                self, imgsize=thumb_size, size=(thumb_size + 20, thumb_size + 20)
            )
        else:
            import numpy as np
            self._thumbnail_panel = wx.StaticBitmap(self, size=(thumb_size, thumb_size))
            self._controller.set_thumbnail_callback(self._update_thumbnail, every_n=10)

    def _update_thumbnail(self, frame: "object") -> None:
        if self._thumbnail_panel is None:
            return
        import numpy as np
        img = frame.image if hasattr(frame, "image") else frame
        if img.ndim == 2:
            img_rgb = np.stack([img] * 3, axis=-1)
        else:
            img_rgb = img
        h, w = img_rgb.shape[:2]
        sz = self._thumbnail_panel.GetSize()
        scale = min(sz.width / max(w, 1), sz.height / max(h, 1))
        nw, nh = max(1, int(w * scale)), max(1, int(h * scale))
        img_8 = (img_rgb / max(img_rgb.max(), 1) * 255).astype(np.uint8)
        bmp = wx.Bitmap.FromBuffer(w, h, img_8.tobytes())
        bmp_img = bmp.ConvertToImage().Scale(nw, nh, wx.IMAGE_QUALITY_NORMAL)
        wx.CallAfter(self._thumbnail_panel.SetBitmap, wx.Bitmap(bmp_img))

    def _build_scandb_selector(self, instrument_name: str) -> None:
        try:
            from epicsscan.scandb import ScanDB, InstrumentDB
            scandb = ScanDB()
            instdb = InstrumentDB(scandb)
            positions = [p.name for p in instdb.get_positions(instrument_name)]
        except Exception:
            _log.warning(f"AreaDetectorFrame: could not load ScanDB instrument {instrument_name!r}")
            return
        if len(positions) < 2:
            return

        panel = wx.Panel(self)
        sizer = wx.BoxSizer(wx.HORIZONTAL)
        sizer.Add(wx.StaticText(panel, label=f" {instrument_name}:"), 0, wx.ALIGN_CENTER_VERTICAL)
        self._scandb_sel = wx.Choice(panel, choices=positions)
        self._scandb_sel.SetSelection(0)
        btn = wx.Button(panel, label="Go To", size=(55, -1))
        btn.Bind(wx.EVT_BUTTON, self._on_scandb_go)
        sizer.Add(self._scandb_sel, 0, wx.ALIGN_CENTER_VERTICAL | wx.LEFT, 4)
        sizer.Add(btn, 0, wx.ALIGN_CENTER_VERTICAL | wx.LEFT, 4)
        panel.SetSizer(sizer)
        self.GetSizer().Insert(0, panel, 0, wx.EXPAND | wx.ALL, 2)
        self.Layout()
        self._scandb = scandb
        self._scandb_instname = instrument_name
        self._instdb = instdb

    def _on_scandb_go(self, event=None) -> None:
        posname = self._scandb_sel.GetStringSelection()
        try:
            self._instdb.restore_position(self._scandb_instname, posname)
        except Exception:
            _log.exception(f"AreaDetectorFrame: error moving to ScanDB position {posname!r}")

    def _on_close(self, event: wx.CloseEvent) -> None:
        self._controller.shutdown()
        event.Skip()


class AreaDetectorApp(wx.App):
    """Standalone wx.App for the AD Viewer."""

    def __init__(
        self,
        prefix: str = "",
        pv_name: str = "",
        config_file: str = "",
        protocol: str = "pva",
        dark: Optional[ColorTheme] = None,
        light: Optional[ColorTheme] = None,
    ) -> None:
        self._prefix = prefix
        self._pv_name = pv_name
        self._config_file = config_file
        self._protocol = protocol
        self._dark = dark
        self._light = light
        super().__init__(False)

    def OnInit(self) -> bool:
        self.SetAppDisplayName("AD Viewer")

        if sys.platform == "darwin":
            with suppress(Exception):
                from Foundation import NSBundle
                info = NSBundle.mainBundle().infoDictionary()
                if info is not None:
                    info["CFBundleName"] = "AD Viewer"
            _set_dock_icon()

        AppTheme(dark=self._dark, light=self._light)

        pv_name = self._pv_name
        protocol = self._protocol
        prefix = self._prefix
        config: "ADConfig | PVAConfig | None" = None

        if pv_name or prefix:
            if not pv_name:
                pv_name = _build_pva_pv(prefix)
            if self._config_file:
                config = ADConfig(self._config_file)
        else:
            pv_name, config, protocol, prefix = self._run_connect_dialog()
            if pv_name is None:
                return False

        AreaDetectorFrame(pv_name=pv_name, config=config, protocol=protocol, prefix=prefix)
        return True

    def _run_connect_dialog(self) -> "tuple[str | None, ADConfig | None, str, str]":
        recent_prefixes = read_recents_file(RECENT_PREFIXES_FILE)
        recent_configs = read_recents_file(RECENT_CONFIGS_FILE)

        dlg = PVAConnectDialog(parent=None, recent_prefixes=recent_prefixes, recent_configs=recent_configs)
        response = dlg.get_response()
        dlg.Destroy()

        if not response.ok:
            return None, None, "pva", ""

        protocol = getattr(response, "protocol", "pva")

        if response.mode == "prefix":
            prefix = response.prefix
            if not prefix.endswith(":"):
                prefix = prefix + ":"
            pva_suffix = _DEFAULT_PVA_SUFFIX
            if protocol == "pva":
                identifier = prefix + pva_suffix
            else:
                identifier = prefix

            safe = prefix.rstrip(":").replace(":", "_").replace("/", "_")
            config_path = Path(get_configfolder()) / f"adviewer_{safe}.yaml"
            if not config_path.exists():
                config = ADConfig()
                config.config["prefix"] = prefix
                config.config["protocol"] = protocol
                config.write(str(config_path))
            else:
                config = ADConfig(str(config_path))

            _update_recents(RECENT_PREFIXES_FILE, recent_prefixes, prefix)
            _update_recents(RECENT_CONFIGS_FILE, recent_configs, str(config_path))
            return identifier, config, protocol, prefix

        else:
            config_file = response.config_file
            if not config_file or not Path(config_file).exists():
                FlatMessageDialog(None, "Config file not found.", "Error").ShowModal()
                return None, None, "pva", ""

            config = ADConfig(config_file)
            cfg = config.config
            prefix = cfg.get("prefix", "")
            if not prefix:
                FlatMessageDialog(None, "Config file does not specify a prefix.", "Error").ShowModal()
                return None, None, "pva", ""

            protocol = cfg.get("protocol") or protocol
            pva_suffix = cfg.get("pva_suffix") or _DEFAULT_PVA_SUFFIX
            if protocol == "pva":
                identifier = _build_pva_pv(prefix, pva_suffix)
            else:
                identifier = prefix

            _update_recents(RECENT_CONFIGS_FILE, recent_configs, config_file)
            return identifier, config, protocol, prefix




def _update_recents(fname: str, current: list[str], new_entry: str) -> None:
    updated = [new_entry] + [x for x in current if x != new_entry]
    write_recents_file(fname, updated[:20])


def _set_frame_icon(frame: wx.Frame) -> None:
    """Set the window/taskbar icon (all platforms)."""
    with suppress(Exception):
        from importlib.resources import as_file
        ico = "pvaviewer.ico" if sys.platform == "win32" else "pvaviewer.icns"
        with as_file(files("epicsapps.icons").joinpath(ico)) as path:
            frame.SetIcon(wx.Icon(str(path)))


def _set_dock_icon() -> None:
    """Set the macOS dock icon from the bundled .icns asset."""
    with suppress(Exception):
        from AppKit import NSApplication, NSImage, NSData
        icon_bytes = files("epicsapps.icons").joinpath("pvaviewer.icns").read_bytes()
        ns_data = NSData.dataWithBytes_length_(icon_bytes, len(icon_bytes))
        ns_image = NSImage.alloc().initWithData_(ns_data)
        NSApplication.sharedApplication().setApplicationIconImage_(ns_image)


def run_adviewer(
    prefix: str = "",
    pv_name: str = "",
    config_file: str = "",
    protocol: str = "pva",
    dark: Optional[ColorTheme] = None,
    light: Optional[ColorTheme] = None,
) -> None:
    if sys.platform == "win32":
        try:
            wx.App.SetDPIAwareness(wx.DPI_AWARENESS_CTX_PER_MONITOR_AWARE_V2)
        except AttributeError:
            import ctypes
            ctypes.windll.shcore.SetProcessDpiAwareness(2)

    app = AreaDetectorApp(prefix=prefix, pv_name=pv_name, config_file=config_file,
                      protocol=protocol, dark=dark, light=light)
    app.MainLoop()

