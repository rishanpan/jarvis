//! Window, pointer and keyboard control. Windows-only by design; everywhere
//! else every entry point returns `operator_not_supported` with a reason, and
//! the caller's policy checks still ran first.
//!
//! Nothing here is reachable by argument alone: the caller has already checked
//! the policy flags and, for pointer/keyboard, consumed a per-call approval.

use crate::{OpError, WindowInfo};

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum WindowAction {
    Focus,
    Minimize,
    Close,
}

impl WindowAction {
    pub fn parse(s: &str) -> Result<WindowAction, OpError> {
        match s {
            "focus" => Ok(WindowAction::Focus),
            "minimize" => Ok(WindowAction::Minimize),
            "close" => Ok(WindowAction::Close),
            other => Err(OpError::bad_request(format!(
                "unknown window action '{other}'; expected focus, minimize or close"
            ))),
        }
    }

    pub fn as_str(self) -> &'static str {
        match self {
            WindowAction::Focus => "focus",
            WindowAction::Minimize => "minimize",
            WindowAction::Close => "close",
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum MouseButton {
    Left,
    Right,
    Middle,
}

impl MouseButton {
    pub fn parse(s: &str) -> Result<MouseButton, OpError> {
        match s {
            "left" => Ok(MouseButton::Left),
            "right" => Ok(MouseButton::Right),
            "middle" => Ok(MouseButton::Middle),
            other => Err(OpError::bad_request(format!(
                "unknown mouse button '{other}'; expected left, right or middle"
            ))),
        }
    }

    pub fn as_str(self) -> &'static str {
        match self {
            MouseButton::Left => "left",
            MouseButton::Right => "right",
            MouseButton::Middle => "middle",
        }
    }
}

/// Typed text is bounded so one call cannot hold the input queue for minutes.
pub const MAX_TYPED_CHARS: usize = 4096;

pub fn check_click_point(x: i32, y: i32) -> Result<(), OpError> {
    // Refuse absurd coordinates instead of clamping into some other screen.
    if !(-32_768..=32_767).contains(&x) || !(-32_768..=32_767).contains(&y) {
        return Err(OpError::bad_request("click coordinates are out of range"));
    }
    Ok(())
}

pub fn check_text(text: &str) -> Result<(), OpError> {
    if text.is_empty() {
        return Err(OpError::bad_request("nothing to type"));
    }
    if text.chars().count() > MAX_TYPED_CHARS {
        return Err(OpError::bad_request(format!(
            "at most {MAX_TYPED_CHARS} characters can be typed in one call"
        )));
    }
    Ok(())
}

#[cfg(windows)]
mod imp {
    use super::*;
    use windows_sys::Win32::Foundation::{BOOL, HWND, LPARAM};
    use windows_sys::Win32::UI::Input::KeyboardAndMouse::{
        SendInput, INPUT, INPUT_0, INPUT_KEYBOARD, INPUT_MOUSE, KEYBDINPUT, KEYBD_EVENT_FLAGS,
        KEYEVENTF_KEYUP, KEYEVENTF_UNICODE, MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP,
        MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP, MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP,
        MOUSEINPUT, VIRTUAL_KEY,
    };
    use windows_sys::Win32::UI::WindowsAndMessaging::{
        EnumWindows, GetWindowTextLengthW, GetWindowTextW, GetWindowThreadProcessId, IsWindow,
        IsWindowVisible, PostMessageW, SetCursorPos, SetForegroundWindow, ShowWindow, SW_MINIMIZE,
        SW_RESTORE, WM_CLOSE,
    };

    fn hwnd_of(id: u64) -> HWND {
        id as usize as HWND
    }

    fn title_of(hwnd: HWND) -> String {
        unsafe {
            let len = GetWindowTextLengthW(hwnd);
            if len <= 0 {
                return String::new();
            }
            let mut buf = vec![0u16; len as usize + 1];
            let written = GetWindowTextW(hwnd, buf.as_mut_ptr(), buf.len() as i32);
            if written <= 0 {
                return String::new();
            }
            String::from_utf16_lossy(&buf[..written as usize])
        }
    }

    fn pid_of(hwnd: HWND) -> u32 {
        let mut pid = 0u32;
        unsafe {
            GetWindowThreadProcessId(hwnd, &mut pid);
        }
        pid
    }

    unsafe extern "system" fn collect(hwnd: HWND, lparam: LPARAM) -> BOOL {
        let out = &mut *(lparam as *mut Vec<WindowInfo>);
        if IsWindowVisible(hwnd) == 0 {
            return 1;
        }
        let title = title_of(hwnd);
        if title.is_empty() {
            return 1;
        }
        out.push(WindowInfo {
            id: hwnd as usize as u64,
            title,
            pid: pid_of(hwnd),
            visible: true,
        });
        1
    }

    pub fn list_windows() -> Result<Vec<WindowInfo>, OpError> {
        let mut out: Vec<WindowInfo> = Vec::new();
        let ok = unsafe {
            EnumWindows(
                Some(collect),
                &mut out as *mut Vec<WindowInfo> as LPARAM,
            )
        };
        if ok == 0 && out.is_empty() {
            return Err(OpError::io("EnumWindows failed"));
        }
        out.sort_by(|a, b| a.title.cmp(&b.title).then(a.id.cmp(&b.id)));
        Ok(out)
    }

    /// Act on one exact window handle that the caller already matched to the
    /// policy. The handle is re-checked here because a window can close between
    /// the enumeration and the action.
    pub fn window_action(id: u64, action: WindowAction) -> Result<(), OpError> {
        let hwnd = hwnd_of(id);
        unsafe {
            if IsWindow(hwnd) == 0 {
                return Err(OpError::not_supported(
                    "that window no longer exists",
                ));
            }
            match action {
                WindowAction::Focus => {
                    ShowWindow(hwnd, SW_RESTORE);
                    if SetForegroundWindow(hwnd) == 0 {
                        return Err(OpError::io(
                            "Windows refused to bring that window to the foreground",
                        ));
                    }
                }
                WindowAction::Minimize => {
                    ShowWindow(hwnd, SW_MINIMIZE);
                }
                WindowAction::Close => {
                    if PostMessageW(hwnd, WM_CLOSE, 0, 0) == 0 {
                        return Err(OpError::io("could not post WM_CLOSE to that window"));
                    }
                }
            }
        }
        Ok(())
    }

    fn key_input(flags: KEYBD_EVENT_FLAGS, scan: u16) -> INPUT {
        INPUT {
            r#type: INPUT_KEYBOARD,
            Anonymous: INPUT_0 {
                ki: KEYBDINPUT {
                    wVk: 0 as VIRTUAL_KEY,
                    wScan: scan,
                    dwFlags: flags,
                    time: 0,
                    dwExtraInfo: 0,
                },
            },
        }
    }

    unsafe fn send(inputs: &[INPUT]) -> usize {
        SendInput(
            inputs.len() as u32,
            inputs.as_ptr(),
            std::mem::size_of::<INPUT>() as i32,
        ) as usize
    }

    pub fn pointer_click(x: i32, y: i32, button: MouseButton) -> Result<(), OpError> {
        let (down, up) = match button {
            MouseButton::Left => (MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP),
            MouseButton::Right => (MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP),
            MouseButton::Middle => (MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP),
        };
        let make = |flags: u32| INPUT {
            r#type: INPUT_MOUSE,
            Anonymous: INPUT_0 {
                mi: MOUSEINPUT {
                    dx: 0,
                    dy: 0,
                    mouseData: 0,
                    dwFlags: flags,
                    time: 0,
                    dwExtraInfo: 0,
                },
            },
        };
        unsafe {
            if SetCursorPos(x, y) == 0 {
                return Err(OpError::io("SetCursorPos failed"));
            }
            let inputs = [make(down), make(up)];
            if send(&inputs) != inputs.len() {
                return Err(OpError::io("SendInput refused the click"));
            }
        }
        Ok(())
    }

    pub fn key_type(text: &str) -> Result<(), OpError> {
        let units: Vec<u16> = text.encode_utf16().collect();
        // Two events per UTF-16 unit, in chunks so one rejection is attributable.
        for chunk in units.chunks(128) {
            let mut inputs: Vec<INPUT> = Vec::with_capacity(chunk.len() * 2);
            for unit in chunk {
                inputs.push(key_input(KEYEVENTF_UNICODE, *unit));
                inputs.push(key_input(KEYEVENTF_UNICODE | KEYEVENTF_KEYUP, *unit));
            }
            let sent = unsafe { send(&inputs) };
            if sent != inputs.len() {
                return Err(OpError::io(format!(
                    "SendInput accepted {sent} of {} key events",
                    inputs.len()
                )));
            }
        }
        Ok(())
    }
}

#[cfg(not(windows))]
mod imp {
    use super::*;

    const REASON: &str =
        "window, pointer and keyboard control is Windows-only; this build has no native input path";

    pub fn list_windows() -> Result<Vec<WindowInfo>, OpError> {
        Err(OpError::not_supported(REASON))
    }

    pub fn window_action(_id: u64, _action: WindowAction) -> Result<(), OpError> {
        Err(OpError::not_supported(REASON))
    }

    pub fn pointer_click(_x: i32, _y: i32, _button: MouseButton) -> Result<(), OpError> {
        Err(OpError::not_supported(REASON))
    }

    pub fn key_type(_text: &str) -> Result<(), OpError> {
        Err(OpError::not_supported(REASON))
    }
}

pub use imp::{key_type, list_windows, pointer_click, window_action};

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn window_actions_are_a_closed_set() {
        assert_eq!(WindowAction::parse("focus").unwrap(), WindowAction::Focus);
        assert_eq!(
            WindowAction::parse("minimize").unwrap(),
            WindowAction::Minimize
        );
        assert_eq!(WindowAction::parse("close").unwrap(), WindowAction::Close);
        assert!(WindowAction::parse("Focus").is_err());
        assert!(WindowAction::parse("kill").is_err());
    }

    #[test]
    fn mouse_buttons_are_a_closed_set() {
        assert_eq!(MouseButton::parse("left").unwrap(), MouseButton::Left);
        assert!(MouseButton::parse("LEFT").is_err());
        assert!(MouseButton::parse("side").is_err());
    }

    #[test]
    fn click_points_and_text_are_bounded() {
        assert!(check_click_point(0, 0).is_ok());
        assert!(check_click_point(100_000, 0).is_err());
        assert!(check_text("").is_err());
        assert!(check_text("hello").is_ok());
        assert!(check_text(&"a".repeat(MAX_TYPED_CHARS + 1)).is_err());
    }

    #[cfg(not(windows))]
    #[test]
    fn non_windows_builds_say_not_supported_with_a_reason() {
        let err = list_windows().unwrap_err();
        assert_eq!(err.code, crate::NOT_SUPPORTED);
        assert!(err.reason.contains("Windows-only"));
        assert_eq!(pointer_click(1, 1, MouseButton::Left).unwrap_err().code, crate::NOT_SUPPORTED);
        assert_eq!(key_type("a").unwrap_err().code, crate::NOT_SUPPORTED);
        assert_eq!(
            window_action(1, WindowAction::Focus).unwrap_err().code,
            crate::NOT_SUPPORTED
        );
    }
}
