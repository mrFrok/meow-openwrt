//! Containment checks for config-supplied provider paths (issue #429).
//!
//! A `path:` on a rule- or proxy-provider is attacker-influenced whenever the
//! config document arrives over the REST API (`PUT /configs`), so every path
//! read or written on behalf of a provider must stay inside the provider
//! cache directory — mirroring mihomo's `C.Path.IsSafePath` guard.
//!
//! meow-openwrt: the check is lexical only, exactly like mihomo's. Symlinks
//! already present under the provider directory are followed: only the
//! administrator can create them (a config cannot), and OpenWrt front-ends
//! point provider dirs at tmpfs through such links.

use std::path::{Component, Path, PathBuf};
use tracing::warn;

/// Name of the escape-hatch environment variable, mirroring mihomo.
const SKIP_ENV: &str = "SKIP_SAFE_PATH_CHECK";

/// Mirror of mihomo's `SKIP_SAFE_PATH_CHECK` escape hatch: when the env var
/// holds a truthy value, containment failures are downgraded to a prominent
/// `warn!` and the out-of-root path is allowed.
///
/// mihomo parses the variable with Go's `strconv.ParseBool`
/// (`allowUnsafePath, _ := strconv.ParseBool(os.Getenv("SKIP_SAFE_PATH_CHECK"))`),
/// so exactly `1`/`t`/`T`/`true`/`TRUE`/`True` enable it; anything else —
/// including an unset or empty variable — keeps the check ON.
fn skip_safe_path_check() -> bool {
    std::env::var(SKIP_ENV).is_ok_and(|v| go_parse_bool_truthy(&v))
}

/// mihomo's `SAFE_PATHS`: extra roots, separated like `PATH`, that provider
/// paths may live under besides the provider directory — the sanctioned way
/// to point providers at, e.g., a tmpfs (OpenWrt) without dropping the
/// guard. Compared lexically, like the provider directory itself.
///
/// Environment is process-global and `SAFE_PATHS` is set before launch in
/// every supported deployment, so the parsed roots are computed once and
/// pinned behind a `OnceLock`.
fn safe_paths() -> &'static SafePaths {
    static SAFE_PATHS: std::sync::OnceLock<SafePaths> = std::sync::OnceLock::new();
    SAFE_PATHS.get_or_init(|| {
        SafePaths::from_lexical(
            std::env::var_os("SAFE_PATHS")
                .map(|v| split_safe_paths(&v))
                .unwrap_or_default(),
        )
    })
}

/// Parse the `SAFE_PATHS` list into normalized absolute roots: split like
/// `PATH`, then — matching mihomo's per-entry `strings.TrimSpace` — a
/// padded entry is honoured trimmed and an empty one dropped, as is any
/// non-absolute one (a relative root could never contain the absolute
/// target it is compared against).
fn split_safe_paths(v: &std::ffi::OsStr) -> Vec<PathBuf> {
    std::env::split_paths(v)
        .map(|p| match p.to_str() {
            Some(s) => PathBuf::from(s.trim()),
            None => p,
        })
        .filter(|p| !p.as_os_str().is_empty() && p.is_absolute())
        .filter_map(|p| normalize_absolute(&p).ok())
        .collect()
}

/// The parsed `SAFE_PATHS` roots (normalized, absolute).
#[derive(Default)]
struct SafePaths {
    lexical: Vec<PathBuf>,
}

impl SafePaths {
    fn from_lexical(lexical: Vec<PathBuf>) -> Self {
        Self { lexical }
    }
}

/// The truthy half of Go's `strconv.ParseBool` accepted values.
fn go_parse_bool_truthy(value: &str) -> bool {
    matches!(value, "1" | "t" | "T" | "true" | "TRUE" | "True")
}

/// Resolve `requested` against `base` and require the result to stay inside
/// `base`.
///
/// Robust to `..` traversal (paths are lexically normalized before the prefix
/// check) and absolute paths (allowed only when they already point inside
/// `base`). Symlinks are not resolved (mihomo parity, see the module docs).
///
/// Escape hatch (mihomo parity): setting `SKIP_SAFE_PATH_CHECK=1` in the
/// environment downgrades a containment failure to a prominent `warn!` and
/// lets the out-of-root path through — a migration path for configs that
/// legitimately point providers outside the cache dir. It defaults OFF; with
/// the variable unset the containment guarantee from issue #429 is fully
/// intact.
///
/// Returns the normalized absolute path that callers must use for the actual
/// I/O, so the checked path and the opened path cannot diverge lexically.
pub(crate) fn resolve_contained(base: &Path, requested: &Path) -> Result<PathBuf, String> {
    resolve_contained_impl(base, requested, skip_safe_path_check(), safe_paths(), false)
}

fn resolve_contained_impl(
    base: &Path,
    requested: &Path,
    skip_check: bool,
    safe: &SafePaths,
    redact_input: bool,
) -> Result<PathBuf, String> {
    let abs_base = normalize_absolute(base)?;
    let joined = if requested.is_absolute() {
        requested.to_path_buf()
    } else {
        abs_base.join(requested)
    };
    let abs_joined = normalize_absolute(&joined)?;
    let in_safe = safe.lexical.iter().any(|root| abs_joined.starts_with(root));
    if !abs_joined.starts_with(&abs_base) && !in_safe {
        if skip_check {
            warn_skip_active(requested, base, "", redact_input);
            return Ok(abs_joined);
        }
        return Err(format!(
            "path '{}' escapes the provider directory '{}'",
            requested.display(),
            base.display()
        ));
    }
    Ok(abs_joined)
}

/// Resolve a controller-supplied filesystem path — the `tls.certificate`
/// and `tls.private-key` inputs of `external-controller-tls` (issue #974)
/// — under the meow home directory, requiring it to stay inside home or a
/// `SAFE_PATHS` root, mirroring mihomo's `C.Path.IsSafePath` check on
/// absolute paths. Returns the normalized path to open so the checked
/// path and the read path cannot diverge lexically.
pub fn resolve_home_contained(requested: &Path) -> Result<PathBuf, String> {
    // Every caller is a TLS-identity load (`certificate`/`private-key`), so
    // the input is credential-bearing material as often as it is a real
    // path: the exemption warning must not echo it (codex r3).
    resolve_contained_impl(
        &meow_common::resolved_home_dir(),
        requested,
        skip_safe_path_check(),
        safe_paths(),
        true,
    )
}

fn warn_skip_active(requested: &Path, base: &Path, how: &str, redact_input: bool) {
    if redact_input {
        warn!(
            "{SKIP_ENV} is set: allowing a redacted input that escapes the provider \
             directory '{}'{how} — the path-containment protection (issue #429) is DISABLED; \
             unset {SKIP_ENV} to restore it",
            base.display(),
        );
    } else {
        warn!(
            "{SKIP_ENV} is set: allowing provider path '{}' that escapes the provider \
             directory '{}'{how} — the path-containment protection (issue #429) is DISABLED; \
             unset {SKIP_ENV} to restore it",
            requested.display(),
            base.display(),
        );
    }
}

/// Make `path` absolute (against the current directory) and lexically fold
/// `.` / `..` components. A `..` at the root is dropped (as the OS would),
/// so an under-flowing traversal can never gain components.
fn normalize_absolute(path: &Path) -> Result<PathBuf, String> {
    let abs = if path.is_absolute() {
        path.to_path_buf()
    } else {
        std::env::current_dir()
            .map_err(|e| format!("cannot resolve current directory: {e}"))?
            .join(path)
    };
    let mut out = PathBuf::new();
    for comp in abs.components() {
        match comp {
            Component::Prefix(_) | Component::RootDir => out.push(comp),
            Component::CurDir => {}
            // `pop()` refuses to remove the root/prefix, so this saturates
            // at the filesystem root instead of underflowing.
            Component::ParentDir => {
                let _ = out.pop();
            }
            Component::Normal(c) => out.push(c),
        }
    }
    Ok(out)
}

/// Canonicalize the deepest existing ancestor of `path` (resolving symlinks)
/// and re-append the — already lexically normalized — non-existing remainder.
pub(crate) fn canonicalize_existing_prefix(path: &Path) -> PathBuf {
    let mut existing = path;
    let mut suffix: Vec<std::ffi::OsString> = Vec::new();
    loop {
        match existing.canonicalize() {
            Ok(canon) => {
                let mut out = canon;
                for c in suffix.iter().rev() {
                    out.push(c);
                }
                return out;
            }
            Err(_) => match existing.parent() {
                Some(parent) => {
                    if let Some(name) = existing.file_name() {
                        suffix.push(name.to_os_string());
                    }
                    existing = parent;
                }
                None => return path.to_path_buf(),
            },
        }
    }
}

/// Canonicalize the deepest existing ancestor of `path`'s *parent*
/// (resolving symlinks) and re-append the remainder lexically — the final
/// component included, never resolved. Containment checks must keep using
/// [`canonicalize_existing_prefix`], which resolves the final component; a
/// write-ordering key cannot, because the writer renames onto the lexical
/// path and rename REPLACES a symlinked final component rather than
/// following it. A key that resolves it changes identity the moment the
/// first write lands — the symlinked spelling keys on the target before
/// the write and on the replaced regular file after it, splitting one
/// cache file into independent write-ordering states (issue #1062 review).
/// Keying only on the parent is stable across that transition, and also
/// across the writer's own `create_dir_all`: intermediate directories the
/// write creates are real directories whose canonical form equals their
/// lexically re-appended spelling, so the key composes identically whether
/// they exist yet or not. (A layout whose intermediate symlinks are
/// themselves swapped out mid-run still rekeys — a containment-relevant
/// mutation far outside the write's own doing.)
///
/// On Windows the key is case-folded wholesale: NTFS is case-insensitive
/// but case-preserving, and the on-disk casing of not-yet-created
/// components is unknowable, so two spellings of one file that differ only
/// in case would otherwise key independently. The fold is lossy for
/// non-UTF-8 paths, which can only ever merge distinct keys — over-shared
/// ordering, the conservative direction — never split one file's
/// spellings. Case-insensitive filesystems exist elsewhere (APFS by
/// default), but only Windows is uniformly so, so elsewhere a case-only
/// spelling change across config generations can still rekey. Written
/// with `cfg!` so every leg type-checks on every host.
pub(crate) fn canonicalize_write_key(path: &Path) -> PathBuf {
    let key = match (path.file_name(), path.parent()) {
        (Some(name), Some(parent)) if !parent.as_os_str().is_empty() => {
            canonicalize_existing_prefix(parent).join(name)
        }
        // A bare relative filename has no directory to anchor on, and a
        // path terminating in a root or prefix has no final component to
        // preserve. Cache paths never reach here — `resolve_contained`
        // always returns normalized absolutes — so the fallback only keeps
        // degenerate inputs deterministic.
        _ => canonicalize_existing_prefix(path),
    };
    if cfg!(windows) {
        return PathBuf::from(key.to_string_lossy().to_lowercase());
    }
    key
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn relative_path_inside_base_is_ok() {
        let dir = tempfile::tempdir().unwrap();
        let got = resolve_contained(dir.path(), Path::new("sub/rules.yaml")).unwrap();
        let base = normalize_absolute(dir.path()).unwrap();
        assert_eq!(got, base.join("sub").join("rules.yaml"));
    }

    #[test]
    fn absolute_path_inside_base_is_ok() {
        let dir = tempfile::tempdir().unwrap();
        let inside = dir.path().join("rules.yaml");
        let got = resolve_contained(dir.path(), &inside).unwrap();
        assert_eq!(got, inside);
    }

    #[test]
    fn dotdot_traversal_is_rejected() {
        let dir = tempfile::tempdir().unwrap();
        let err = resolve_contained(dir.path(), Path::new("../../etc/pwned")).unwrap_err();
        assert!(err.contains("escapes"), "unexpected: {err}");
    }

    #[test]
    fn nested_dotdot_traversal_is_rejected() {
        let dir = tempfile::tempdir().unwrap();
        let err = resolve_contained(dir.path(), Path::new("a/b/../../../evil")).unwrap_err();
        assert!(err.contains("escapes"), "unexpected: {err}");
    }

    #[test]
    fn absolute_path_outside_base_is_rejected() {
        let dir = tempfile::tempdir().unwrap();
        let err = resolve_contained(dir.path(), Path::new("/etc/cron.d/pwned")).unwrap_err();
        assert!(err.contains("escapes"), "unexpected: {err}");
    }

    #[test]
    fn dotdot_stays_inside_base_is_ok() {
        let dir = tempfile::tempdir().unwrap();
        let got = resolve_contained(dir.path(), Path::new("sub/../rules.yaml")).unwrap();
        assert!(got.ends_with("rules.yaml"));
        assert!(!got.to_string_lossy().contains(".."));
    }

    #[cfg(unix)]
    #[test]
    fn symlink_under_base_is_followed() {
        // mihomo parity: an administrator's symlink (e.g. providers -> tmpfs)
        // is a lexically contained path and stays accepted.
        let outside = tempfile::tempdir().unwrap();
        let base = tempfile::tempdir().unwrap();
        std::os::unix::fs::symlink(outside.path(), base.path().join("link")).unwrap();
        let got = resolve_contained(base.path(), Path::new("link/rules.yaml")).unwrap();
        assert!(
            got.ends_with("link/rules.yaml"),
            "unexpected: {}",
            got.display()
        );
    }

    // -- SKIP_SAFE_PATH_CHECK escape hatch (mihomo parity) ------------------
    //
    // The skip flag is injected as a bool so these tests cannot race on the
    // process-global environment; `skip_safe_path_check()` itself is covered
    // by the `go_parse_bool_truthy` table below plus the pass-through in
    // `resolve_contained`.

    #[test]
    fn escape_hatch_off_rejects_out_of_root_paths() {
        let dir = tempfile::tempdir().unwrap();
        for p in ["../../etc/pwned", "/etc/cron.d/pwned"] {
            let err = resolve_contained_impl(
                dir.path(),
                Path::new(p),
                false,
                &SafePaths::default(),
                false,
            )
            .expect_err("skip=false must keep the containment guarantee");
            assert!(err.contains("escapes"), "path {p}: unexpected: {err}");
        }
    }

    #[test]
    fn escape_hatch_on_allows_out_of_root_paths_with_warning() {
        let dir = tempfile::tempdir().unwrap();
        let got = resolve_contained_impl(
            dir.path(),
            Path::new("/etc/cron.d/pwned"),
            true,
            &SafePaths::default(),
            false,
        )
        .expect("skip=true must allow the out-of-root path");
        // `/etc/...` is root-relative rather than absolute on Windows (no
        // drive prefix), so the impl anchors it on the base's drive and the
        // result is `C:\etc\cron.d\pwned`. Assert on the properties that
        // matter on every platform: the requested path came back intact, and
        // it really does sit outside the base. Join the suffix so the
        // comparison is component-wise with native separators.
        assert!(
            got.ends_with(Path::new("etc").join("cron.d").join("pwned")),
            "unexpected: {}",
            got.display()
        );
        assert!(
            !got.starts_with(normalize_absolute(dir.path()).unwrap()),
            "must have escaped the base: {}",
            got.display()
        );
        // Traversal is still lexically normalized before being handed back.
        let got = resolve_contained_impl(
            dir.path(),
            Path::new("sub/../../outside"),
            true,
            &SafePaths::default(),
            false,
        )
        .unwrap();
        assert!(!got.to_string_lossy().contains(".."));
    }

    /// mihomo `strings.TrimSpace` per `SplitList` entry: padded roots are
    /// honoured trimmed, empty and relative entries dropped, `..` folded.
    #[test]
    fn safe_paths_entries_are_trimmed_and_filtered() {
        let abs_a = tempfile::tempdir().unwrap();
        let abs_b = tempfile::tempdir().unwrap();
        let joined = std::env::join_paths([
            PathBuf::from(format!("  {}  ", abs_a.path().display())),
            PathBuf::from("relative/dir"),
            abs_b
                .path()
                .join("..")
                .join(abs_b.path().file_name().unwrap()),
        ])
        .unwrap();
        let got = split_safe_paths(&joined);
        assert_eq!(
            got,
            vec![abs_a.path().to_path_buf(), abs_b.path().to_path_buf()],
            "the padded entry must survive trimmed, `..` must fold, the \
             relative entry must drop"
        );
    }

    /// mihomo `SAFE_PATHS`: an absolute path under a listed root is
    /// accepted; one outside every root is still refused.
    #[test]
    fn safe_paths_admit_a_listed_root() {
        let tmpfs = tempfile::tempdir().unwrap();
        let elsewhere = tempfile::tempdir().unwrap();
        let base = tempfile::tempdir().unwrap();
        let safe = SafePaths::from_lexical(vec![tmpfs.path().to_path_buf()]);
        resolve_contained_impl(
            base.path(),
            &tmpfs.path().join("x.yaml"),
            false,
            &safe,
            false,
        )
        .expect("absolute path under a SAFE_PATHS root");
        resolve_contained_impl(
            base.path(),
            &elsewhere.path().join("x"),
            false,
            &safe,
            false,
        )
        .expect_err("path outside every root");
    }

    #[test]
    fn escape_hatch_env_parsing_matches_go_parse_bool() {
        for truthy in ["1", "t", "T", "true", "TRUE", "True"] {
            assert!(go_parse_bool_truthy(truthy), "{truthy} must enable");
        }
        for falsy in ["", "0", "false", "f", "yes", "on", "2", " true", "true "] {
            assert!(!go_parse_bool_truthy(falsy), "{falsy:?} must NOT enable");
        }
    }

    #[cfg(unix)]
    #[test]
    fn symlinked_base_still_contains_its_own_files() {
        // e.g. macOS `/tmp` -> `/private/tmp`: base given via the symlink,
        // target expressed through the same symlink must stay accepted.
        let real = tempfile::tempdir().unwrap();
        let holder = tempfile::tempdir().unwrap();
        let alias = holder.path().join("alias");
        std::os::unix::fs::symlink(real.path(), &alias).unwrap();
        resolve_contained(&alias, Path::new("rules.yaml")).expect("contained path must resolve");
    }

    /// The write-ordering key resolves the parent but re-appends the final
    /// component lexically — even when it exists as a symlink — so the key
    /// cannot change when a rename replaces that symlink (issue #1062
    /// review).
    #[cfg(unix)]
    #[test]
    fn write_key_never_resolves_the_final_component() {
        let dir = tempfile::tempdir().unwrap();
        let target = dir.path().join("target.yaml");
        std::fs::write(&target, "x").unwrap();
        let link = dir.path().join("live.yaml");
        std::os::unix::fs::symlink(&target, &link).unwrap();
        assert_eq!(
            canonicalize_write_key(&link),
            canonicalize_existing_prefix(dir.path()).join("live.yaml"),
            "the symlinked final component must survive lexically"
        );
        // The parent chain still resolves: a symlinked intermediate
        // directory keys on its target, matching where rename's
        // intermediate-component resolution actually writes.
        let elsewhere = tempfile::tempdir().unwrap();
        std::os::unix::fs::symlink(elsewhere.path(), dir.path().join("ram")).unwrap();
        assert_eq!(
            canonicalize_write_key(&dir.path().join("ram").join("p.yaml")),
            canonicalize_existing_prefix(elsewhere.path()).join("p.yaml"),
            "intermediate symlinks must keep resolving"
        );
    }
}
