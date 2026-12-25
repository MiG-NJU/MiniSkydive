// Keep the console subsystem for redirected pipes. The parent uses CREATE_NO_WINDOW.
use serde_json::{json, Value};
use std::io::{self, BufRead, Write};
use tauri::{Manager, PhysicalPosition, WebviewWindow, WindowEvent};

fn emit(msg: Value) {
    let mut out = io::stdout().lock();
    let _ = writeln!(out, "{msg}");
    let _ = out.flush();
}

#[tauri::command]
fn appearance() -> (String, String) {
    let mut args = std::env::args().skip(2);
    (args.next().unwrap_or_else(|| "black".into()),
     args.next().unwrap_or_else(|| "65".into()))
}

fn geometry(w: &WebviewWindow, kind: &str) {
    if let (Ok(pos), Ok(size)) = (w.outer_position(), w.outer_size()) {
        emit(json!({"kind": kind, "version": 1, "skin": appearance().0,
            "rect": [pos.x, pos.y, pos.x + size.width as i32, pos.y + size.height as i32]}));
    }
}

#[tauri::command]
async fn pet_event(window: WebviewWindow, kind: String) -> Result<(), String> {
    match kind.as_str() {
        "ready" => {
            window.show().map_err(|e| e.to_string())?;
            geometry(&window, "ready");
        }
        "click" | "menu" => emit(json!({"kind": kind})),
        "drag" => window.start_dragging().map_err(|e| e.to_string())?,
        "failed" => window.app_handle().exit(1),
        _ => return Err("unknown interaction".into()),
    }
    Ok(())
}

fn read_parent(w: WebviewWindow) {
    for line in io::stdin().lock().lines() {
        let Ok(line) = line else { break };
        let Ok(msg) = serde_json::from_str::<Value>(&line) else { continue };
        match msg["kind"].as_str() {
            Some("pose") if msg["version"] == 1 => {
                // Only re-serialized JSON can enter the local, offline webview.
                if w.eval(format!("window.petPose?.({msg})")).is_err() {
                    break;
                }
            }
            Some("passthrough") => {
                let Some(enabled) = msg["enabled"].as_bool() else { continue };
                let Some(id) = msg["id"].as_u64() else { continue };
                let handle = w.clone();
                if w.run_on_main_thread(move || {
                    if handle.set_ignore_cursor_events(enabled).is_ok() {
                        emit(json!({"kind": "ack", "id": id}));
                    }
                }).is_err() { break; }
            }
            Some("quit") => break,
            _ => {}
        }
    }
    w.app_handle().exit(0);
}

fn main() {
    if std::env::args().nth(1).as_deref() != Some("--miniskydive") {
        return;
    }
    tauri::Builder::default()
        .invoke_handler(tauri::generate_handler![pet_event, appearance])
        .setup(|app| {
            let w = app.get_webview_window("main").unwrap();
            w.set_ignore_cursor_events(true)?;
            if let Some(m) = w.primary_monitor()? {
                let size = w.outer_size()?;
                let area = m.work_area();
                w.set_position(PhysicalPosition::new(
                    area.position.x + (area.size.width.saturating_sub(size.width) as i32 - 16).max(0),
                    area.position.y + (area.size.height.saturating_sub(size.height) as i32 - 12).max(0),
                ))?;
            }
            let view = w.clone();
            w.on_window_event(move |event| {
                if matches!(event, WindowEvent::Moved(_) | WindowEvent::Resized(_) |
                            WindowEvent::ScaleFactorChanged { .. }) {
                    geometry(&view, "position");
                }
            });
            std::thread::spawn(move || read_parent(w));
            Ok(())
        })
        .run(tauri::generate_context!())
        .expect("MiniSkydive companion failed");
}
