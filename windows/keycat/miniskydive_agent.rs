//! MiniSkydive-specific entry point for KeyCat Slim's MIT-licensed native renderer.
//! Uses the upstream Scene, keyboard, cat geometry and GPU renderer unchanged.
//! No global input hooks, sockets, audio, or native settings are enabled here.
use std::cell::RefCell;
use std::io::{self, BufRead, Write};
use std::sync::mpsc;
use std::time::{Duration, Instant};

use keycat_core::behavior::{HitZone, Scene, CROP_H, CROP_W};
use keycat_core::coats::Look;
use serde_json::{json, Value};
use windows::core::w;
use windows::Win32::Foundation::{HINSTANCE, HWND, LPARAM, LRESULT, POINT, RECT, WPARAM};
use windows::Win32::Graphics::Gdi::{GetMonitorInfoW, MonitorFromPoint, MONITORINFO, MONITOR_DEFAULTTOPRIMARY};
use windows::Win32::System::Com::{CoInitializeEx, CoUninitialize, COINIT_APARTMENTTHREADED};
use windows::Win32::System::LibraryLoader::GetModuleHandleW;
use windows::Win32::UI::HiDpi::{GetDpiForWindow, SetProcessDpiAwarenessContext, DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2};
use windows::Win32::UI::Input::KeyboardAndMouse::{ReleaseCapture, SetCapture};
use windows::Win32::UI::WindowsAndMessaging::*;
use crate::renderer::Renderer;

#[link(name = "user32")]
extern "system" {
    fn SetWindowDisplayAffinity(hwnd: isize, affinity: u32) -> i32;
}

struct App {
    hwnd: HWND,
    scene: Scene,
    renderer: Renderer,
    press: Option<(POINT, RECT)>,
    passthrough: bool,
    transparent: bool,
    keys: (bool, bool),
    mouse_down: bool,
    mouse_pos: Option<(f32, f32)>,
    target: Option<(f32, f32)>,
    state: String,
}

thread_local! {
    static APP: RefCell<Option<App>> = const { RefCell::new(None) };
}

fn emit(value: Value) {
    let mut out = io::stdout().lock();
    let _ = writeln!(out, "{}", value);
    let _ = out.flush();
}

fn rect(hwnd: HWND) -> RECT {
    let mut r = RECT::default();
    unsafe { let _ = GetWindowRect(hwnd, &mut r); }
    r
}

fn dpi(hwnd: HWND) -> f32 {
    (unsafe { GetDpiForWindow(hwnd) }.max(96)) as f32 / 96.
}

fn pointer() -> POINT {
    let mut p = POINT::default();
    unsafe { let _ = GetCursorPos(&mut p); }
    p
}

impl App {
    fn emit_ui(&self, kind: &str) {
        let r = rect(self.hwnd);
        emit(json!({"kind":kind, "rect":[r.left,r.top,r.right,r.bottom]}));
    }

    fn hover_hit(&self) -> bool {
        let p = pointer();
        let r = rect(self.hwnd);
        let f = dpi(self.hwnd);
        self.scene.hit_test((p.x-r.left) as f32/f, (p.y-r.top) as f32/f) != HitZone::None
    }

    fn update_hit(&mut self) {
        let transparent = self.passthrough || (self.press.is_none() && !self.hover_hit());
        if self.transparent == transparent { return; }
        self.transparent = transparent;
        unsafe {
            let mut ex = GetWindowLongW(self.hwnd, GWL_EXSTYLE) as u32;
            if transparent { ex |= WS_EX_TRANSPARENT.0; } else { ex &= !WS_EX_TRANSPARENT.0; }
            SetWindowLongW(self.hwnd, GWL_EXSTYLE, ex as i32);
        }
    }

    fn move_drag(&mut self) {
        if let Some((p, r)) = self.press {
            let q = pointer();
            if (q.x-p.x).abs()+(q.y-p.y).abs() > 5 {
                unsafe { let _ = SetWindowPos(self.hwnd, Some(HWND_TOPMOST),
                    r.left+q.x-p.x, r.top+q.y-p.y, 0, 0, SWP_NOACTIVATE|SWP_NOSIZE); }
            }
        }
    }

    fn release_inputs(&mut self) {
        if self.keys.0 { self.scene.on_key("KeyF", false); }
        if self.keys.1 { self.scene.on_key("KeyJ", false); }
        if self.mouse_down { self.scene.on_mouse_button(false); }
        self.keys = (false,false);
        self.mouse_down = false;
        self.mouse_pos = None;
    }

    fn pose(&mut self, msg: &Value) {
        let state = msg["state"].as_str().unwrap_or("idle");
        if state != self.state {
            if state == "thinking" { self.scene.curious_now(1.5); }
            if state == "done" { self.scene.on_head_double_click(); }
            if matches!(state, "stopped" | "error" | "idle") { self.release_inputs(); }
            self.state = state.to_string();
        }
        let number = |key: &str| msg[key].as_f64().unwrap_or(0.) as f32;
        let target = msg["point"].as_array().and_then(|a| {
            Some((a.first()?.as_f64()? as f32, a.get(1)?.as_f64()? as f32))
        });
        if state != "idle" && target != self.target {
            if let Some((x,y)) = target {
                let r = rect(self.hwnd);
                let f = dpi(self.hwnd);
                self.scene.on_cursor((x-r.left as f32)/f, (y-r.top as f32)/f);
            }
            self.target = target;
        }
        let keys = (msg["left_key"].as_bool().unwrap_or(false),
                    msg["right_key"].as_bool().unwrap_or(false));
        if keys.0 != self.keys.0 { self.scene.on_key("KeyF", keys.0); }
        if keys.1 != self.keys.1 { self.scene.on_key("KeyJ", keys.1); }
        self.keys = keys;
        if msg["on_mouse"].as_bool().unwrap_or(false) {
            let pos = (number("mouse_x"),number("mouse_y"));
            let (dx,dy) = self.mouse_pos.map_or((8.,0.), |last|
                ((pos.0-last.0)*170.,(pos.1-last.1)*170.));
            self.scene.on_mouse_move(dx,dy);
            self.mouse_pos = Some(pos);
        } else { self.mouse_pos = None; }
        let down = msg["mouse_down"].as_bool().unwrap_or(false);
        if down != self.mouse_down { self.scene.on_mouse_button(down); }
        self.mouse_down = down;
    }

    fn resize(&mut self) {
        let f = dpi(self.hwnd);
        let (w,h) = ((CROP_W as f32*0.82*f) as i32,(CROP_H as f32*0.82*f) as i32);
        let r = rect(self.hwnd);
        unsafe { let _ = SetWindowPos(self.hwnd, Some(HWND_TOPMOST), r.left,r.top,w,h,SWP_NOACTIVATE); }
        self.scene.set_viewport(w as f32/f,h as f32/f);
        let _ = self.renderer.resize(w as u32,h as u32);
    }
}

unsafe extern "system" fn wnd_proc(hwnd: HWND, msg: u32, wp: WPARAM, lp: LPARAM) -> LRESULT {
    match msg {
        WM_DESTROY => { PostQuitMessage(0); return LRESULT(0); }
        WM_LBUTTONDOWN | WM_LBUTTONUP | WM_RBUTTONUP | WM_MOUSEMOVE | WM_DPICHANGED => {
            let handled = APP.with(|cell| {
                let Ok(mut slot) = cell.try_borrow_mut() else { return false; };
                let Some(a) = slot.as_mut() else { return false; };
                match msg {
                    WM_LBUTTONDOWN if !a.passthrough && a.hover_hit() => {
                        a.press = Some((pointer(),rect(hwnd)));
                        let _ = SetCapture(hwnd);
                    }
                    WM_MOUSEMOVE => a.move_drag(),
                    WM_LBUTTONUP => {
                        if let Some((p,_)) = a.press.take() {
                            let _ = ReleaseCapture();
                            let q = pointer();
                            if (q.x-p.x).abs()+(q.y-p.y).abs() <= 5 { a.emit_ui("click"); }
                            else { a.emit_ui("position"); }
                        }
                    }
                    WM_RBUTTONUP if !a.passthrough && a.hover_hit() => a.emit_ui("menu"),
                    WM_DPICHANGED => a.resize(),
                    _ => {}
                }
                true
            });
            if handled { return LRESULT(0); }
        }
        _ => {}
    }
    DefWindowProcW(hwnd,msg,wp,lp)
}

pub fn run() {
    let (tx,rx) = mpsc::channel::<Value>();
    std::thread::spawn(move || {
        for line in io::stdin().lock().lines().map_while(Result::ok) {
            if let Ok(message) = serde_json::from_str::<Value>(&line) {
                if tx.send(message).is_err() { return; }
            }
        }
        let _ = tx.send(json!({"kind":"quit"}));
    });
    unsafe {
        let _ = SetProcessDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2);
        let _ = CoInitializeEx(None,COINIT_APARTMENTTHREADED);
    }
    let hinst = unsafe { GetModuleHandleW(None).ok().map(|m| HINSTANCE(m.0)) };
    let cls = w!("MiniSkydiveNativePet");
    unsafe {
        let wc = WNDCLASSW { lpfnWndProc:Some(wnd_proc), hInstance:hinst.unwrap_or_default(),
            hCursor:LoadCursorW(None,IDC_HAND).unwrap_or_default(), lpszClassName:cls,..Default::default() };
        let _ = RegisterClassW(&wc);
    }
    let hwnd = unsafe { CreateWindowExW(WS_EX_NOREDIRECTIONBITMAP|WS_EX_TOPMOST|WS_EX_TOOLWINDOW|
        WS_EX_NOACTIVATE|WS_EX_TRANSPARENT,cls,w!("MiniSkydive Pet"),WS_POPUP,0,0,360,368,
        None,None,hinst,None).expect("create MiniSkydive pet") };
    let f = dpi(hwnd);
    let (w,h) = ((CROP_W as f32*0.82*f) as i32,(CROP_H as f32*0.82*f) as i32);
    let mut monitor = MONITORINFO { cbSize:std::mem::size_of::<MONITORINFO>() as u32,..Default::default() };
    unsafe {
        let m = MonitorFromPoint(POINT{x:0,y:0},MONITOR_DEFAULTTOPRIMARY);
        let _ = GetMonitorInfoW(m,&mut monitor);
        let _ = SetWindowPos(hwnd,Some(HWND_TOPMOST),monitor.rcWork.right-w-20,
            monitor.rcWork.bottom-h-20,w,h,SWP_NOACTIVATE);
        let _ = SetWindowDisplayAffinity(hwnd.0 as isize,0x11);
    }
    let mut scene = Scene::new();
    scene.set_viewport(w as f32/f,h as f32/f);
    scene.set_look(Look::default());
    scene.privacy = true;
    scene.sound_enabled = false;
    let renderer = Renderer::new(hwnd,w as u32,h as u32,&scene).expect("initialise KeyCat renderer");
    APP.with(|c| *c.borrow_mut()=Some(App{hwnd,scene,renderer,press:None,passthrough:false,
        transparent:true,keys:(false,false),mouse_down:false,mouse_pos:None,target:None,state:"idle".into()}));
    unsafe { let _ = ShowWindow(hwnd,SW_SHOWNOACTIVATE); }
    APP.with(|c| { if let Some(a)=c.borrow().as_ref() { a.emit_ui("ready"); }});
    let mut last=Instant::now();
    'main: loop {
        let mut msg=MSG::default();
        unsafe {
            while PeekMessageW(&mut msg,None,0,0,PM_REMOVE).as_bool() {
                if msg.message==WM_QUIT { break 'main; }
                let _=TranslateMessage(&msg);
                DispatchMessageW(&msg);
            }
        }
        let quit=APP.with(|c| {
            let mut slot=c.borrow_mut();
            let Some(a)=slot.as_mut() else {return true;};
            while let Ok(v)=rx.try_recv() {
                match v["kind"].as_str() {
                    Some("quit") => return true,
                    Some("pose") => a.pose(&v),
                    Some("passthrough") => {
                        a.passthrough=v["enabled"].as_bool().unwrap_or(false);
                        a.update_hit();
                        emit(json!({"kind":"ack","id":v["id"]}));
                    }
                    _=>{}
                }
            }
            let now=Instant::now();
            let dt=now.saturating_duration_since(last).as_secs_f32().min(0.1);
            last=now;
            a.move_drag();
            a.scene.step(dt);
            a.update_hit();
            a.renderer.render(&mut a.scene);
            false
        });
        if quit { break; }
        std::thread::sleep(Duration::from_millis(16));
    }
    APP.with(|c| {let _=c.borrow_mut().take();});
    unsafe { let _=DestroyWindow(hwnd); CoUninitialize(); }
}
