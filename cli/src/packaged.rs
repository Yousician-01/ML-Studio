//! Structural contract for a prepared runtime; this is not artifact authentication.
use anyhow::{Context as _, Result, ensure};
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use std::{
    fs,
    io::Read,
    path::{Path, PathBuf},
};
use walkdir::WalkDir;

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Manifest {
    pub schema_version: u32,
    pub application_version: String,
    pub os: String,
    pub arch: String,
    pub python: Python,
    pub node_major: u32,
    pub backend: Backend,
    pub frontend: Frontend,
    pub control: Control,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Python {
    pub executable: String,
    pub version: String,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Backend {
    pub version: String,
    pub factory: String,
    pub resources: String,
    pub port: u16,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Frontend {
    pub version: String,
    pub entry: String,
    pub port: u16,
    pub api_base_url: String,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Control {
    pub bridge: String,
    pub node_signals: String,
}

#[derive(Clone, Debug)]
pub struct Package {
    pub root: PathBuf,
    pub manifest: Manifest,
    pub manifest_sha256: String,
    pub backend_root: PathBuf,
    pub frontend_root: PathBuf,
    pub frontend_entry: PathBuf,
    pub bridge: PathBuf,
    #[cfg(windows)]
    pub node_signals: PathBuf,
    pub python: PathBuf,
}

/// Resolve portable relative components, including existing ancestor symlinks.
/// Missing final paths are allowed so an explicit Python override remains usable.
pub fn safe_relative(root: &Path, relative: &str) -> Result<PathBuf> {
    let root = root
        .canonicalize()
        .context("Cannot resolve package path root")?;
    ensure!(!relative.is_empty(), "Package path cannot be empty");
    let mut path = root.clone();
    for component in relative.split('/') {
        ensure!(
            !component.is_empty()
                && component != "."
                && component != ".."
                && !component.contains(['\\', ':'])
                && !component.chars().any(char::is_control)
                && !component.ends_with(['.', ' ']),
            "Invalid portable package path: {relative:?}"
        );
        path.push(component);
        // symlink_metadata detects dangling links too; do not treat them as absent.
        match fs::symlink_metadata(&path) {
            Ok(_) => {
                contained(&root, &path)?;
            }
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => {}
            Err(error) => {
                return Err(error).with_context(|| format!("Cannot inspect {}", path.display()));
            }
        }
    }
    Ok(path)
}

fn contained(root: &Path, path: &Path) -> Result<PathBuf> {
    let canonical = path
        .canonicalize()
        .with_context(|| format!("Cannot resolve package resource {}", path.display()))?;
    ensure!(
        canonical.starts_with(root),
        "Package resource escapes runtime root: {}",
        path.display()
    );
    Ok(canonical)
}

fn file(root: &Path, path: &Path) -> Result<()> {
    let canonical = contained(root, path)?;
    ensure!(
        canonical.is_file(),
        "Missing package file: {}",
        path.display()
    );
    Ok(())
}

fn directory(root: &Path, path: &Path) -> Result<()> {
    let canonical = contained(root, path)?;
    ensure!(
        canonical.is_dir(),
        "Missing package directory: {}",
        path.display()
    );
    Ok(())
}

fn tree(root: &Path, path: &Path) -> Result<()> {
    // Follow links to validate all dependencies that the server can expose/import.
    // WalkDir also rejects cyclic links instead of accepting an incomplete scan.
    for entry in WalkDir::new(path).follow_links(true) {
        let entry =
            entry.with_context(|| format!("Cannot inspect package tree {}", path.display()))?;
        contained(root, entry.path())?;
    }
    Ok(())
}

fn nonempty_file(root: &Path, path: &Path) -> Result<()> {
    file(root, path)?;
    ensure!(
        fs::metadata(path)?.len() > 0,
        "Empty package resource: {}",
        path.display()
    );
    Ok(())
}

fn version(value: &str, name: &str) -> Result<()> {
    ensure!(
        !value.trim().is_empty() && !value.chars().any(char::is_control),
        "Invalid {name} version"
    );
    Ok(())
}

pub fn load(root: &Path) -> Result<Package> {
    let root = root
        .canonicalize()
        .context("Cannot resolve packaged runtime root")?;
    ensure!(root.is_dir(), "Packaged runtime root is not a directory");
    let manifest_path = root.join("manifest.json");
    file(&root, &manifest_path).context("Packaged runtime requires manifest.json")?;
    let mut bytes = Vec::new();
    fs::File::open(&manifest_path)?
        .take(65537)
        .read_to_end(&mut bytes)?;
    ensure!(bytes.len() <= 65536, "Package manifest.json exceeds 64 KiB");
    let manifest: Manifest =
        serde_json::from_slice(&bytes).context("Invalid packaged manifest.json")?;
    ensure!(
        manifest.schema_version == 1,
        "Unsupported package schema_version {}; expected 1",
        manifest.schema_version
    );
    ensure!(
        manifest.os == std::env::consts::OS,
        "Package OS {} is incompatible with {}",
        manifest.os,
        std::env::consts::OS
    );
    ensure!(
        manifest.arch == std::env::consts::ARCH,
        "Package architecture {} is incompatible with {}",
        manifest.arch,
        std::env::consts::ARCH
    );
    version(&manifest.application_version, "application")?;
    version(&manifest.backend.version, "backend")?;
    version(&manifest.frontend.version, "frontend")?;
    let pieces: Vec<_> = manifest.python.version.split('.').collect();
    ensure!(
        pieces.len() == 3
            && pieces.iter().all(|piece| !piece.is_empty()
                && piece.bytes().all(|byte| byte.is_ascii_digit())
                && piece.parse::<u32>().is_ok()),
        "Python version must have exactly three numeric components"
    );
    ensure!(
        manifest.node_major >= 22,
        "Package requires Node major >= 22"
    );
    ensure!(
        manifest.backend.factory == "mlstudio.main:create_app",
        "Unsupported backend factory; expected mlstudio.main:create_app"
    );
    ensure!(
        manifest.backend.port > 0
            && manifest.frontend.port > 0
            && manifest.backend.port != manifest.frontend.port,
        "Package backend/frontend ports must be nonzero and distinct"
    );
    ensure!(
        manifest.frontend.api_base_url
            == format!("http://127.0.0.1:{}/api/v1", manifest.backend.port),
        "Frontend compiled API endpoint must match http://127.0.0.1:<backend-port>/api/v1"
    );

    let backend_root = safe_relative(&root, &manifest.backend.resources)?;
    directory(&root, &backend_root)?;
    file(&root, &backend_root.join("alembic.ini"))?;
    file(&root, &backend_root.join("alembic/env.py"))?;
    let revisions = backend_root.join("alembic/versions");
    directory(&root, &revisions)?;
    let mut has_revision = false;
    for entry in fs::read_dir(&revisions)? {
        let path = entry?.path();
        if path.extension().is_some_and(|extension| extension == "py")
            && path.is_file()
            && fs::metadata(&path)?.len() > 0
        {
            contained(&root, &path)?;
            has_revision = true;
        }
    }
    ensure!(
        has_revision,
        "Package requires nonempty Alembic revision .py files in {}",
        revisions.display()
    );
    let frontend_entry = safe_relative(&root, &manifest.frontend.entry)?;
    ensure!(
        frontend_entry
            .file_name()
            .is_some_and(|name| name == "server.js"),
        "Frontend entry must be standalone server.js"
    );
    file(&root, &frontend_entry)?;
    // Use the real cwd depth when constructing Windows' relative preload argv.
    let frontend_root = contained(
        &root,
        frontend_entry
            .parent()
            .context("Missing standalone frontend parent")?,
    )?;
    let frontend_package = frontend_root.join("package.json");
    file(&root, &frontend_package)?;
    let metadata: serde_json::Value = serde_json::from_slice(&fs::read(&frontend_package)?)
        .context("Invalid standalone frontend package.json")?;
    ensure!(
        metadata.get("version").and_then(serde_json::Value::as_str)
            == Some(manifest.frontend.version.as_str()),
        "Standalone frontend package.json version disagrees with manifest"
    );
    nonempty_file(&root, &frontend_root.join(".next/BUILD_ID"))?;
    ensure!(
        !fs::read_to_string(frontend_root.join(".next/BUILD_ID"))?
            .trim()
            .is_empty(),
        "Package .next/BUILD_ID is blank"
    );
    let static_root = frontend_root.join(".next/static");
    directory(&root, &static_root)?;
    ensure!(
        fs::read_dir(&static_root)?.next().transpose()?.is_some(),
        "Package .next/static is empty"
    );
    for relative in [
        "node_modules/next/package.json",
        "public/monaco/assets/editor.worker.js",
        "public/monaco/LICENSE",
        "public/monaco/ThirdPartyNotices.txt",
    ] {
        file(&root, &frontend_root.join(relative))?;
    }
    let bridge = safe_relative(&root, &manifest.control.bridge)?;
    let node_signals = safe_relative(&root, &manifest.control.node_signals)?;
    file(&root, &bridge)?;
    file(&root, &node_signals)?;
    let python = safe_relative(&root, &manifest.python.executable)?;
    for path in [
        backend_root.as_path(),
        frontend_root.as_path(),
        bridge.parent().context("Missing bridge parent")?,
        node_signals
            .parent()
            .context("Missing node signals parent")?,
    ] {
        tree(&root, path)?;
    }
    Ok(Package {
        root,
        manifest,
        manifest_sha256: format!("{:x}", Sha256::digest(&bytes)),
        backend_root,
        frontend_root,
        frontend_entry,
        bridge,
        #[cfg(windows)]
        node_signals,
        python,
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::{Value, json};

    // Structural unit fixtures only: these are not runnable production assets.
    struct Fixture(PathBuf);
    impl Fixture {
        fn new() -> Self {
            let fixture =
                Self(std::env::temp_dir().join(format!("mls-package-{}", uuid::Uuid::new_v4())));
            for file in [
                "app/backend/alembic.ini",
                "app/backend/alembic/env.py",
                "app/backend/alembic/versions/001.py",
                "app/frontend/server.js",
                "app/frontend/.next/BUILD_ID",
                "app/frontend/.next/static/chunk.js",
                "app/frontend/node_modules/next/package.json",
                "app/frontend/public/monaco/assets/editor.worker.js",
                "app/frontend/public/monaco/LICENSE",
                "app/frontend/public/monaco/ThirdPartyNotices.txt",
                "app/cli/bridge.py",
                "app/cli/node-signals.cjs",
            ] {
                let path = fixture.0.join(file);
                fs::create_dir_all(path.parent().unwrap()).unwrap();
                fs::write(path, "unit fixture").unwrap();
            }
            fs::write(
                fixture.0.join("app/frontend/package.json"),
                r#"{"version":"0.2.0"}"#,
            )
            .unwrap();
            fixture.write(&fixture.manifest());
            fixture
        }
        fn manifest(&self) -> Value {
            json!({"schema_version":1,"application_version":"0.6.0",
                "os":std::env::consts::OS,"arch":std::env::consts::ARCH,
                "python":{"executable":"env/bin/python","version":"3.12.1"},
                "node_major":22,
                "backend":{"version":"0.2.0","factory":"mlstudio.main:create_app","resources":"app/backend","port":18000},
                "frontend":{"version":"0.2.0","entry":"app/frontend/server.js","port":13000,"api_base_url":"http://127.0.0.1:18000/api/v1"},
                "control":{"bridge":"app/cli/bridge.py","node_signals":"app/cli/node-signals.cjs"}})
        }
        fn write(&self, manifest: &Value) {
            fs::write(
                self.0.join("manifest.json"),
                serde_json::to_vec(manifest).unwrap(),
            )
            .unwrap();
        }
    }
    impl Drop for Fixture {
        fn drop(&mut self) {
            let _ = fs::remove_dir_all(&self.0);
        }
    }

    #[test]
    fn valid_package_allows_missing_python_for_explicit_override() {
        let fixture = Fixture::new();
        let package = load(&fixture.0).unwrap();
        assert_eq!(package.manifest.application_version, "0.6.0");
        assert_eq!(package.manifest_sha256.len(), 64);
        assert!(!package.python.exists());
        assert!(package.frontend_entry.is_file());
    }

    #[test]
    fn node_signal_adapter_remains_required_on_every_platform() {
        let fixture = Fixture::new();
        fs::remove_file(fixture.0.join("app/cli/node-signals.cjs")).unwrap();
        assert!(load(&fixture.0).is_err());
    }

    #[test]
    fn discovery_keeps_stable_external_state_and_explicit_source_transition() {
        use crate::{Cli, config};
        use clap::Parser;
        let first = Fixture::new();
        let second = Fixture::new();
        let base = Fixture::new();
        let args = |root: &Path| {
            Cli::try_parse_from([
                "mls",
                "--runtime-root",
                root.to_str().unwrap(),
                "--home",
                base.0.join("workspace").to_str().unwrap(),
                "start",
            ])
            .unwrap()
        };
        let original = config::Context::discover_at(&args(&first.0), base.0.clone()).unwrap();
        let relocated = config::Context::discover_at(&args(&second.0), base.0.clone()).unwrap();
        assert_eq!(original.state, relocated.state);
        assert_eq!(original.state, base.0.join("packaged-v1"));
        assert_eq!(original.config.home, relocated.config.home);
        assert!(!original.state.exists()); // Discovery creates no state/workspace.
        assert!(config::Context::discover_at(&args(&first.0), first.0.clone()).is_err());
        fs::write(base.0.join("checkout.json"), "\"remembered checkout\"").unwrap();
        let without_home =
            Cli::try_parse_from(["mls", "--runtime-root", first.0.to_str().unwrap(), "start"])
                .unwrap();
        // Parent MLSTUDIO_HOME is itself an explicit selection.
        if std::env::var_os("MLSTUDIO_HOME").is_none() {
            assert!(config::Context::discover_at(&without_home, base.0.clone()).is_err());
        }
        assert!(config::Context::discover_at(&args(&first.0), base.0.clone()).is_ok());
        let controls = Cli::try_parse_from([
            "mls",
            "--runtime-root",
            first.0.join("missing").to_str().unwrap(),
            "status",
        ])
        .unwrap();
        assert_eq!(
            config::Context::discover_at(&controls, base.0.clone())
                .unwrap()
                .state,
            original.state
        );
    }

    #[test]
    fn rejects_missing_malformed_and_oversized_manifest() {
        let fixture = Fixture::new();
        for bytes in [b"{".to_vec(), vec![b' '; 65537]] {
            fs::write(fixture.0.join("manifest.json"), bytes).unwrap();
            assert!(load(&fixture.0).is_err());
        }
        fs::remove_file(fixture.0.join("manifest.json")).unwrap();
        assert!(load(&fixture.0).is_err());
    }

    #[test]
    fn rejects_incompatible_contracts_and_unknown_fields() {
        let fixture = Fixture::new();
        for (pointer, value) in [
            ("/schema_version", json!(2)),
            ("/os", json!("other")),
            ("/arch", json!("other")),
            ("/node_major", json!(21)),
            ("/python/version", json!("3.12")),
            ("/python/version", json!("3.12.1rc1")),
            ("/backend/factory", json!("other:create_app")),
            ("/backend/port", json!(0)),
            ("/frontend/port", json!(18000)),
            (
                "/frontend/api_base_url",
                json!("http://localhost:18000/api/v1"),
            ),
        ] {
            let mut manifest = fixture.manifest();
            *manifest.pointer_mut(pointer).unwrap() = value;
            fixture.write(&manifest);
            assert!(load(&fixture.0).is_err(), "accepted {pointer}");
        }
        for pointer in ["", "/python", "/backend", "/frontend", "/control"] {
            let mut manifest = fixture.manifest();
            manifest
                .pointer_mut(pointer)
                .unwrap()
                .as_object_mut()
                .unwrap()
                .insert("unknown".into(), json!(true));
            fixture.write(&manifest);
            assert!(
                load(&fixture.0).is_err(),
                "accepted unknown field in {pointer}"
            );
        }
    }

    #[test]
    fn rejects_nonportable_and_escaping_paths() {
        let fixture = Fixture::new();
        for path in [
            "",
            "/tmp/python",
            "../python",
            "env/../python",
            "./python",
            "env//python",
            "C:/python.exe",
            "C:python.exe",
            "env\\python.exe",
            "//host/python",
            "env/py\nthon",
            "env/python.",
        ] {
            assert!(
                safe_relative(&fixture.0, path).is_err(),
                "accepted {path:?}"
            );
        }
    }

    #[test]
    fn rejects_missing_resources_and_frontend_version() {
        for relative in [
            "app/backend/alembic.ini",
            "app/backend/alembic/env.py",
            "app/backend/alembic/versions/001.py",
            "app/frontend/server.js",
            "app/frontend/.next/BUILD_ID",
            "app/frontend/.next/static/chunk.js",
            "app/frontend/node_modules/next/package.json",
            "app/frontend/public/monaco/assets/editor.worker.js",
            "app/frontend/public/monaco/LICENSE",
            "app/frontend/public/monaco/ThirdPartyNotices.txt",
            "app/cli/bridge.py",
            "app/cli/node-signals.cjs",
        ] {
            let fixture = Fixture::new();
            fs::remove_file(fixture.0.join(relative)).unwrap();
            assert!(load(&fixture.0).is_err(), "accepted missing {relative}");
        }
        let fixture = Fixture::new();
        fs::write(
            fixture.0.join("app/frontend/package.json"),
            r#"{"version":"9.0.0"}"#,
        )
        .unwrap();
        assert!(load(&fixture.0).is_err());
    }

    #[test]
    fn rejects_empty_build_id_and_empty_migration() {
        for (relative, contents) in [
            ("app/frontend/.next/BUILD_ID", ""),
            ("app/frontend/.next/BUILD_ID", " \n"),
            ("app/backend/alembic/versions/001.py", ""),
        ] {
            let fixture = Fixture::new();
            fs::write(fixture.0.join(relative), contents).unwrap();
            assert!(load(&fixture.0).is_err(), "accepted empty {relative}");
        }
    }

    #[test]
    fn rejects_recursive_and_missing_python_symlink_escapes() {
        #[cfg(unix)]
        use std::os::unix::fs::symlink;
        #[cfg(windows)]
        use std::os::windows::fs::symlink_dir as symlink;
        let fixture = Fixture::new();
        let outside = Fixture::new();
        if let Err(error) = symlink(&outside.0, fixture.0.join("env")) {
            #[cfg(windows)]
            if error.kind() == std::io::ErrorKind::PermissionDenied
                || error.raw_os_error() == Some(1314)
            {
                eprintln!(
                    "Symlink test requires Windows Developer Mode or symlink privilege: {error}"
                );
                return;
            }
            panic!("Cannot create test symlink: {error}");
        }
        assert!(load(&fixture.0).is_err());
        remove_link(&fixture.0.join("env"));
        for relative in [
            "app/backend/escape",
            "app/frontend/public/escape",
            "app/cli/escape",
        ] {
            symlink(&outside.0, fixture.0.join(relative)).unwrap();
            assert!(load(&fixture.0).is_err());
            remove_link(&fixture.0.join(relative));
        }
    }

    fn remove_link(path: &Path) {
        #[cfg(windows)]
        fs::remove_dir(path).unwrap();
        #[cfg(unix)]
        fs::remove_file(path).unwrap();
    }
}
