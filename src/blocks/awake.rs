//! Keep the laptop awake with its lid closed: a click holds a logind block
//! inhibitor on the lid switch, a second click drops it. Yellow while held.
//!
//! On external power logind ignores a closed lid (HandleLidSwitchExternalPower=
//! ignore); unplugging USB-C falls back to HandleLidSwitch=suspend. The
//! inhibitor stops that one case. Manual suspend still works.
//!
//! The inhibitor is a detached `systemd-inhibit` holding `sleep infinity`, so
//! it outlives a stanley restart. Its pid, which is also its process group,
//! is kept in $XDG_RUNTIME_DIR/stanley-awake.pid.

use super::{dim, icon, Block, Reading};
use crate::protocol::{paint, Role};
use std::fs;
use std::process::{Command, Stdio};

pub struct Awake;

fn pid_file() -> Option<String> {
    Some(format!("{}/stanley-awake.pid", std::env::var("XDG_RUNTIME_DIR").ok()?))
}

fn parse_pid(text: &str) -> Option<i32> {
    text.trim().parse().ok().filter(|&pid| pid > 1)
}

/// The inhibitor's pid, if it still runs. The comm check guards against a
/// stale file naming a reused pid.
fn holder() -> Option<i32> {
    let pid = parse_pid(&fs::read_to_string(pid_file()?).ok()?)?;
    let comm = fs::read_to_string(format!("/proc/{pid}/comm")).ok()?;
    (comm.trim() == "systemd-inhibit").then_some(pid)
}

/// Start the inhibitor. sh is not a group leader, so `setsid` execs in place:
/// `$!` is the inhibitor, and its own session and group. sh exits at once,
/// so the inhibitor is reparented and never becomes stanley's zombie.
fn hold() {
    let Some(file) = pid_file() else { return };
    let out = Command::new("/bin/sh")
        .arg("-c")
        .arg(
            "setsid systemd-inhibit --what=handle-lid-switch --mode=block --who=stanley \
             --why='Kept awake from the bar' sleep infinity </dev/null >/dev/null 2>&1 & echo $!",
        )
        .stdin(Stdio::null())
        .stderr(Stdio::null())
        .output();
    match out.ok().and_then(|o| parse_pid(&String::from_utf8_lossy(&o.stdout))) {
        Some(pid) => {
            if let Err(e) = fs::write(&file, format!("{pid}\n")) {
                eprintln!("stanley: {file}: {e}");
            }
        }
        None => eprintln!("stanley: awake: could not start systemd-inhibit"),
    }
}

/// Stop the inhibitor and its `sleep`: the whole group goes.
fn release(pid: i32) {
    unsafe { libc::kill(-pid, libc::SIGTERM) };
    if let Some(file) = pid_file() {
        let _ = fs::remove_file(file);
    }
}

impl Block for Awake {
    fn click(&mut self, button: u8) -> Option<String> {
        if button == 1 {
            match holder() {
                Some(pid) => release(pid),
                None => hold(),
            }
        }
        None
    }

    fn read(&mut self) -> Reading {
        let on = holder().is_some();
        let style = |s: &str| if on { paint(Role::Warn, s) } else { dim(s) };
        Reading { icon: Some(style(icon::COFFEE)), name: Some(style("AWAKE")), ..Reading::default() }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn pids() {
        assert_eq!(parse_pid("1234\n"), Some(1234));
        assert_eq!(parse_pid(""), None);
        assert_eq!(parse_pid("abc"), None);
        // Never signal init or every process: kill(-1) and kill(-0) are not ours.
        assert_eq!(parse_pid("1"), None);
        assert_eq!(parse_pid("0"), None);
        assert_eq!(parse_pid("-5"), None);
    }
}
