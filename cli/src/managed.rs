//! Managed provisioning orchestrates existing prepared registration and supervision.
use crate::{
    Action, Cli, STOP,
    acquire::{Cache, Expected},
    config::{self, Context, Installation, ManagedBinding},
    extract, install, logs, packaged_install, process,
    release::{self, Release, Trust},
    runtime,
};
use anyhow::{Context as _, Result, bail, ensure};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::{
    collections::{BTreeMap, HashMap},
    fs::{self, File},
    io::Read,
    path::{Path, PathBuf},
    process::Command,
    sync::atomic::Ordering,
    time::{Duration, Instant},
};

#[derive(Clone, Serialize, Deserialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
struct RuntimeEntry {
    path: String,
    kind: String,
    bytes: u64,
    sha256: String,
    link: Option<String>,
}

#[derive(Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct Ready {
    schema_version: u32,
    release_sha256: String,
    files: Vec<RuntimeEntry>,
    prepared_at: u64,
}

const FRONTEND_CACHES: [&str; 2] = [
    "app/frontend/.next/cache",
    "app/frontend/.next/server/route-cache",
];

pub(crate) fn commit_selection(
    path: &Path,
    value: &impl Serialize,
    before: impl FnOnce() -> Result<()>,
) -> Result<()> {
    before()?;
    config::write_json(path, value)
}

fn hash(path: &Path) -> Result<String> {
    let mut file = File::open(path)?;
    let mut hash = Sha256::new();
    let mut bytes = [0u8; 65536];
    loop {
        let count = file.read(&mut bytes)?;
        if count == 0 {
            break;
        }
        hash.update(&bytes[..count]);
    }
    Ok(format!("{:x}", hash.finalize()))
}
fn plain_directory(path: &Path) -> bool {
    let Ok(metadata) = fs::symlink_metadata(path) else {
        return false;
    };
    #[cfg(windows)]
    {
        use std::os::windows::fs::MetadataExt;
        if metadata.file_attributes() & 0x400 != 0 {
            return false;
        }
    }
    metadata.is_dir() && !metadata.is_symlink()
}
fn safe_root(path: &Path, root: &Path) -> Result<()> {
    ensure!(
        config::resolved_location(path)?.starts_with(root.canonicalize()?),
        "Managed path escapes owned root"
    );
    Ok(())
}
fn snapshot(root: &Path) -> Result<Vec<RuntimeEntry>> {
    let canonical = root.canonicalize()?;
    let mut files = Vec::new();
    for item in walkdir::WalkDir::new(root)
        .follow_links(false)
        .min_depth(1)
        .into_iter()
        .filter_entry(|entry| {
            let relative = entry.path().strip_prefix(root).unwrap_or(entry.path());
            !FRONTEND_CACHES
                .iter()
                .any(|cache| relative.starts_with(cache))
                && !matches!(
                    relative.to_str(),
                    Some("ready.json" | "journal.json" | "release.json" | "metrics.json")
                )
        })
    {
        let item = item?;
        ensure!(
            files.len() < 100_000,
            "Installed runtime entry limit exceeded"
        );
        let path = item.path();
        let metadata = fs::symlink_metadata(path)?;
        let link = metadata.file_type().is_symlink();
        #[cfg(windows)]
        let link = {
            use std::os::windows::fs::MetadataExt;
            link || metadata.file_attributes() & 0x400 != 0
        };
        let (kind, bytes, digest, target) = if link {
            ensure!(
                path.canonicalize()?.starts_with(&canonical),
                "Installed link escapes runtime root"
            );
            (
                "link",
                0,
                String::new(),
                Some(
                    fs::read_link(path)?
                        .to_str()
                        .context("Non-UTF8 link target")?
                        .to_owned(),
                ),
            )
        } else if metadata.is_file() {
            // WalkDir never follows links; every ancestor is inventoried separately.
            // Resolving every regular file adds redundant Windows filesystem calls.
            ("file", metadata.len(), String::new(), None)
        } else {
            ensure!(metadata.is_dir(), "Unexpected installed filesystem object");
            ("directory", 0, String::new(), None)
        };
        files.push(RuntimeEntry {
            path: path
                .strip_prefix(root)?
                .to_str()
                .context("Non-UTF8 installed path")?
                .replace('\\', "/"),
            kind: kind.into(),
            bytes,
            sha256: digest,
            link: target,
        });
    }
    // Small-file opens dominate Windows verification. Bound parallelism and still
    // hash every file; neither mtimes nor the ready marker substitute for bytes.
    let workers = std::thread::available_parallelism()
        .map_or(1, |count| count.get())
        .clamp(1, 4);
    let chunk_size = files.len().div_ceil(workers).max(1);
    std::thread::scope(|scope| -> Result<()> {
        let tasks: Vec<_> = files
            .chunks_mut(chunk_size)
            .map(|chunk| {
                scope.spawn(move || -> Result<()> {
                    for entry in chunk.iter_mut().filter(|entry| entry.kind == "file") {
                        entry.sha256 = hash(&root.join(&entry.path))?;
                    }
                    Ok(())
                })
            })
            .collect();
        for task in tasks {
            task.join()
                .map_err(|_| anyhow::anyhow!("Runtime integrity worker failed"))??;
        }
        Ok(())
    })?;
    files.sort_by(|a, b| a.path.cmp(&b.path));
    Ok(files)
}
fn verify_files(root: &Path, files: &[RuntimeEntry]) -> Result<()> {
    ensure!(
        snapshot(root)? == files,
        "Installed runtime tree changed (missing, modified, additional files or links)"
    );
    for relative in FRONTEND_CACHES {
        let cache = root.join(relative);
        let present = match fs::symlink_metadata(&cache) {
            Ok(_) => true,
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => false,
            Err(error) => return Err(error.into()),
        };
        if present {
            ensure!(
                plain_directory(&cache),
                "Writable frontend cache must be a plain owned directory"
            );
            for entry in walkdir::WalkDir::new(&cache).follow_links(false) {
                let entry = entry?;
                let metadata = fs::symlink_metadata(entry.path())?;
                ensure!(
                    !metadata.file_type().is_symlink(),
                    "Frontend cache cannot contain links"
                );
                #[cfg(windows)]
                {
                    use std::os::windows::fs::MetadataExt;
                    ensure!(
                        metadata.file_attributes() & 0x400 == 0,
                        "Frontend cache cannot contain reparse points"
                    );
                }
            }
        }
    }
    Ok(())
}

fn stage(root: &Path, phase: &str, dev: bool) -> Result<()> {
    ensure!(
        !STOP.load(Ordering::SeqCst),
        "Provisioning cancelled; retry safely reuses verified cache"
    );
    println!("Managed runtime: {phase}");
    config::write_json(
        &root.join("journal.json"),
        &json!({"schema_version":1,"phase":phase,"updated_at":config::now()}),
    )?;
    // Explicit development-only fault hooks support real process-interruption tests.
    if dev && std::env::var("MLS_PROVISION_FAIL_STAGE").as_deref() == Ok(phase) {
        bail!("Injected development provisioning failure at {phase}");
    }
    if dev && std::env::var("MLS_PROVISION_PAUSE_STAGE").as_deref() == Ok(phase) {
        std::thread::sleep(Duration::from_secs(20));
    }
    Ok(())
}
fn execute(mut command: Command, label: &str) -> Result<Vec<u8>> {
    ensure!(!STOP.load(Ordering::SeqCst), "Provisioning cancelled");
    println!("Managed runtime: {label}");
    let output = process::output(&mut command, Duration::from_secs(900))?;
    ensure!(
        output.status.success(),
        "{label} failed; prior installation remains selected. {}",
        String::from_utf8_lossy(&output.stderr).trim()
    );
    Ok(output.stdout)
}
fn python_command(python: &Path, cwd: &Path) -> Command {
    let mut command = Command::new(python);
    command
        .current_dir(cwd)
        .args(["-I", "-B"])
        .env("PYTHONUTF8", "1")
        .env(
            "PIP_CONFIG_FILE",
            if cfg!(windows) { "NUL" } else { "/dev/null" },
        )
        .env("PIP_NO_INDEX", "1")
        .env("GIT_PYTHON_REFRESH", "quiet")
        .env_remove("PIP_INDEX_URL")
        .env_remove("PIP_EXTRA_INDEX_URL")
        .env_remove("PYTHONPATH")
        .env_remove("PYTHONHOME");
    command
}
fn node(args: &Cli, release: &Release, base: &Path) -> Result<PathBuf> {
    let saved = config::read_json::<config::Config>(&base.join("packaged-v1/config.json")).ok();
    let choice = args
        .node
        .as_deref()
        .or_else(|| saved.as_ref().and_then(|v| v.node.as_deref()))
        .unwrap_or(Path::new("node"));
    let node = install::executable(choice)?.canonicalize()?;
    let mut command = Command::new(&node);
    command
        .args([
            "-p",
            "JSON.stringify({version:process.versions.node,arch:process.arch})",
        ])
        .env_remove("NODE_OPTIONS")
        .env_remove("NODE_PATH");
    let info: Value =
        serde_json::from_slice(&execute(command, "Checking external Node identity")?)?;
    ensure!(
        info["version"].as_str().is_some_and(|version| release
            .node
            .tested
            .iter()
            .any(|tested| tested == version)),
        "Unsupported Node version; this release has acceptance evidence only for {:?}. Pass --node with the intended executable",
        release.node.tested
    );
    let expected = if release.compatibility.arch == "aarch64" {
        "arm64"
    } else {
        "x64"
    };
    ensure!(
        info["arch"] == expected,
        "Node architecture differs from native release target"
    );
    Ok(node)
}
fn context(args: &Cli, root: &Path, node: Option<&Path>) -> Result<Context> {
    let mut prepared = args.clone();
    prepared.runtime_root = Some(root.to_path_buf());
    prepared.managed = None;
    prepared.trust_file = None;
    prepared.offline = false;
    prepared.development = false;
    prepared.ca_cert = None;
    prepared.python = Some(config::venv_python(&root.join("env")));
    if let Some(node) = node {
        prepared.node = Some(node.to_path_buf());
    }
    Context::discover(&prepared)
}
fn selected(base: &Path, args: &Cli) -> Result<Installation> {
    let selected: Installation = config::read_json(&base.join("packaged-v1/installation.json"))
        .context("No managed installation selected")?;
    let binding = selected
        .managed_release
        .as_ref()
        .context("The selected installation is not a managed release")?;
    ensure!(
        Some(binding.application_version.as_str()) == args.managed.as_deref(),
        "Selected managed release differs from requested release; no fallback performed"
    );
    ensure!(
        binding.development == args.development,
        "Development selection requires the matching explicit --development mode"
    );
    Ok(selected)
}
fn binding(release: &Release, args: &Cli) -> ManagedBinding {
    ManagedBinding {
        application_version: release.application_version.clone(),
        target: release.target.clone(),
        manifest_sha256: release.id(),
        development: args.development,
    }
}
fn location(base: &str, name: &str) -> Result<String> {
    release::safe_filename(name)?;
    if base.starts_with("https:") {
        Ok(release::https_url(base)?.join(name)?.to_string())
    } else {
        Ok(Path::new(base)
            .join(name)
            .to_str()
            .context("Non-UTF8 artifact source")?
            .to_owned())
    }
}
fn trusted_release(
    trust: &Trust,
    cache: &Cache,
    base: &Path,
    args: &Cli,
) -> Result<(Release, Vec<u8>)> {
    if let Ok(installed) = selected(base, args)
        && installed
            .managed_release
            .as_ref()
            .is_some_and(|b| b.manifest_sha256 == trust.manifest.sha256)
        && let Ok(bytes) = fs::read(installed.repo.join("release.json"))
        && let Ok(release) = Release::parse(&bytes, trust)
    {
        return Ok((release, bytes));
    }
    let path = cache.obtain(
        &trust.manifest.location,
        &Expected {
            filename: "release.json".into(),
            sha256: trust.manifest.sha256.clone(),
            bytes: trust.manifest.bytes,
        },
    )?;
    let bytes = fs::read(path)?;
    let release = Release::parse(&bytes, trust)?;
    Ok((release, bytes))
}
fn ready(root: &Path, release: &Release) -> Result<Ready> {
    let ready: Ready = config::read_json(&root.join("ready.json"))?;
    ensure!(
        ready.schema_version == 1
            && ready.release_sha256 == release.id()
            && !ready.files.is_empty(),
        "Runtime readiness does not match trusted release"
    );
    ensure!(
        hash(&root.join("release.json"))? == release.id(),
        "Stored release manifest changed"
    );
    verify_files(root, &ready.files)?;
    crate::packaged::load(root)?;
    Ok(ready)
}
fn interpreter(root: &Path, release: &Release) -> Result<PathBuf> {
    let executable = release.python.distribution["executable"]
        .as_str()
        .context("Missing managed Python executable")?;
    let python = crate::packaged::safe_relative(root, executable)?;
    let mut command = python_command(&python, root);
    command.args(["-c","import json,platform,struct,sys,sysconfig,ssl,sqlite3,venv,ctypes; print(json.dumps({'version':platform.python_version(),'machine':platform.machine().lower(),'bits':struct.calcsize('P')*8,'abi':'cp'+str(sys.version_info.major)+str(sys.version_info.minor),'gil_disabled':bool(sysconfig.get_config_var('Py_GIL_DISABLED'))}))"]);
    let info: Value = serde_json::from_slice(&execute(
        command,
        "Validating managed Python and standard library",
    )?)?;
    ensure!(
        info["version"] == release.python.version
            && info["abi"] == release.python.abi
            && info["bits"] == 64
            && info["gil_disabled"] == false,
        "Managed Python version/ABI/bitness/GIL differs from trusted release"
    );
    let machine = info["machine"].as_str().unwrap_or("");
    ensure!(
        if release.compatibility.arch == "aarch64" {
            matches!(machine, "arm64" | "aarch64")
        } else {
            matches!(machine, "amd64" | "x86_64")
        },
        "Managed Python architecture differs from release"
    );
    Ok(python)
}
fn validate_environment(root: &Path, release: &Release) -> Result<()> {
    let python = config::venv_python(&root.join("env"));
    let lock: Value = config::read_json(&root.join("wheelhouse/lock.json"))?;
    let mut expected = BTreeMap::new();
    for wheel in lock["wheels"].as_array().context("Missing locked wheels")? {
        expected.insert(
            wheel["name"]
                .as_str()
                .context("Invalid locked distribution")?
                .replace('_', "-")
                .to_ascii_lowercase(),
            wheel["version"]
                .as_str()
                .context("Missing locked version")?
                .to_owned(),
        );
    }
    expected.insert("mlstudio".into(), release.components.backend.clone());
    config::write_json(&root.join("expected-distributions.json"), &expected)?;
    let mut command = python_command(&python, root);
    command.args(["-c","import json,sys,ensurepip,re; from pathlib import Path; from importlib import metadata; import mlstudio; import numpy,pandas,scipy,sklearn,mlflow; from mlstudio.db.resources import resource_root; from mlstudio.db.revision import required_heads; norm=lambda s:re.sub(r'[-_.]+','-',s).lower(); expected=json.loads(Path(sys.argv[1]).read_text()); expected['pip']=ensurepip.version(); actual={norm(d.metadata['Name']):d.version for d in metadata.distributions()}; assert actual==expected, 'Installed distributions differ from approved wheel lock'; dist=metadata.distribution('mlstudio'); assert not json.loads(dist.read_text('direct_url.json') or '{}').get('dir_info',{}).get('editable',False), 'Editable backend'; assert Path(mlstudio.__file__).resolve().is_relative_to(Path(sys.prefix).resolve()), 'Backend outside final environment'; assert '_resources' in str(resource_root()) and required_heads(), 'Bundled migrations unavailable'; print('Approved environment, native ML imports, non-editable backend and bundled migrations verified')"]).arg(root.join("expected-distributions.json"));
    execute(
        command,
        "Validating exact installed distribution set and wheel resources",
    )?;
    Ok(())
}
fn prepare(
    root: &Path,
    release: &Release,
    files: &HashMap<String, PathBuf>,
    args: &Cli,
    times: &mut BTreeMap<String, f64>,
) -> Result<Ready> {
    let result = (|| -> Result<Ready> {
        stage(root, "extracting", args.development)?;
        let start = Instant::now();
        let app = root.join("application-stage");
        let app_members = extract::extract_zip(&files["application"], &app)?;
        extract::verify_inventory(&app, &app_members)?;
        let embedded: crate::packaged::Manifest = config::read_json(&app.join("manifest.json"))?;
        ensure!(
            serde_json::to_value(&embedded)? == serde_json::to_value(&release.runtime_manifest)?,
            "Embedded runtime manifest differs from trusted release"
        );
        // Move resources before creating the venv. The environment is NEVER moved.
        fs::rename(app.join("app"), root.join("app"))?;
        fs::rename(app.join("manifest.json"), root.join("manifest.json"))?;
        extract::extract_python(&files["python"], &root.join("python-stage"))?;
        fs::rename(root.join("python-stage/python"), root.join("python"))?;
        extract::extract_zip(&files["wheelhouse"], &root.join("wheelhouse"))?;
        extract::verify_wheelhouse(&root.join("wheelhouse"), &files["lock"])?;
        let wheel = release.artifact("backend-wheel")?;
        let installed_wheel = root.join("app/backend").join(&wheel.filename);
        ensure!(
            hash(&installed_wheel)? == wheel.sha256
                && fs::metadata(&installed_wheel)?.len() == wheel.bytes,
            "Embedded backend wheel differs from trusted artifact"
        );
        crate::packaged::load(root)?;
        times.insert("extraction_seconds".into(), start.elapsed().as_secs_f64());
        stage(root, "preparing_env", args.development)?;
        let start = Instant::now();
        let managed = interpreter(root, release)?;
        let mut command = python_command(&managed, root);
        command.args(["-m", "venv"]).arg(root.join("env"));
        execute(
            command,
            "Creating isolated environment at its final unique path",
        )?;
        times.insert("environment_seconds".into(), start.elapsed().as_secs_f64());
        stage(root, "installing_wheels", args.development)?;
        let start = Instant::now();
        let python = config::venv_python(&root.join("env"));
        let mut command = python_command(&python, root);
        command
            .args([
                "-m",
                "pip",
                "install",
                "--no-index",
                "--no-deps",
                "--only-binary=:all:",
                "--find-links",
            ])
            .arg(root.join("wheelhouse/wheels"))
            .arg("--require-hashes")
            .arg("-r")
            .arg(root.join("wheelhouse/requirements.txt"));
        execute(command, "Installing hash-locked runtime wheels offline")?;
        let mut command = python_command(&python, root);
        command
            .args(["-m", "pip", "install", "--no-index", "--no-deps"])
            .arg(installed_wheel);
        execute(
            command,
            "Installing the verified non-editable backend wheel",
        )?;
        let mut command = python_command(&python, root);
        command.args(["-m", "pip", "check"]);
        execute(command, "Checking dependency consistency")?;
        times.insert(
            "offline_install_seconds".into(),
            start.elapsed().as_secs_f64(),
        );
        stage(root, "validating", args.development)?;
        let start = Instant::now();
        validate_environment(root, release)?;
        let cache = root.join("app/frontend/.next/cache");
        fs::create_dir_all(&cache)?;
        safe_root(&cache, root)?;
        let probe = cache.join(format!(".write-probe-{}", uuid::Uuid::new_v4()));
        fs::write(&probe, b"")?;
        fs::remove_file(probe)?;
        let ready = Ready {
            schema_version: 1,
            release_sha256: release.id(),
            files: snapshot(root)?,
            prepared_at: config::now(),
        };
        times.insert("validation_seconds".into(), start.elapsed().as_secs_f64());
        Ok(ready)
    })();
    if result.is_err() {
        let _ = config::write_json(
            &root.join("journal.json"),
            &json!({"schema_version":1,"phase":"failed","updated_at":config::now(),"recovery":"Retry creates a new final-path attempt and reuses verified downloads; old attempts and user data retained"}),
        );
    }
    result
}
fn publish(context: &Context, ready: &Ready, release: &Release, args: &Cli) -> Result<()> {
    let settings = context.settings()?;
    for name in ["managed-v1", "managed-dev-v1"] {
        let storage = config::resolved_location(&context.base.join(name))?;
        for path in [&settings.home, &settings.database] {
            let selected = config::resolved_location(path)?;
            ensure!(
                !selected.starts_with(&storage) && !storage.starts_with(&selected),
                "Workspace/database must not overlap managed runtime or download storage"
            );
        }
    }
    // register_with holds existing operation/workspace locks; its atomic final write
    // remains the only active selection. A failed callback cannot switch selection.
    packaged_install::register_with(context, Some(binding(release, args)), || {
        stage(&context.repo, "promoting", args.development)?;
        if !context.repo.join("ready.json").exists() {
            config::write_json(&context.repo.join("ready.json"), ready)?;
        }
        Ok(())
    })
}
fn provision(args: &Cli, base: &Path, home: &Path) -> Result<Context> {
    let started = Instant::now();
    let mut times = BTreeMap::new();
    let trust=Trust::load(args.trust_file.as_deref().context("Managed install/start requires --trust-file with an independently obtained manifest digest")?,args.managed.as_deref().unwrap(),args.development)?;
    let cache = Cache::new(
        home.join("downloads"),
        args.offline,
        trust.allowed_hosts.clone(),
        args.ca_cert.clone(),
    )?;
    let (release, bytes) = trusted_release(&trust, &cache, base, args)?;
    ensure!(
        release.components.cli == env!("CARGO_PKG_VERSION"),
        "Release requires a different CLI component version"
    );
    let node = node(args, &release, base)?;
    let release_dir = home
        .join("releases")
        .join(&release.application_version)
        .join(&release.target)
        // Paths are storage details: retain the full trusted digest in release/
        // readiness/selection records, but leave room for Windows native DLL names.
        .join(&release.id()[..20]);
    if let Ok(installed) = selected(base, args) {
        let expected = binding(&release, args);
        if installed.managed_release.as_ref() == Some(&expected) {
            match ready(&installed.repo, &release) {
                Ok(ready_record) => {
                    println!(
                        "Verified prepared runtime: no artifact acquisition or wheel installation required"
                    );
                    let ctx = context(args, &installed.repo, Some(&node))?;
                    publish(&ctx, &ready_record, &release, args)?;
                    config::write_json(
                        &home.join("last-operation.json"),
                        &json!({"operation":"reuse","seconds":started.elapsed().as_secs_f64(),"network_bytes":0,"runtime_root":ctx.repo}),
                    )?;
                    return Ok(ctx);
                }
                Err(error) => eprintln!(
                    "Selected runtime integrity/readiness failed: {error:#}. It will not be executed; retaining it for diagnosis."
                ),
            }
        }
    }
    fs::create_dir_all(&release_dir)?;
    safe_root(&release_dir, home)?;
    // Ready, unselected attempts can be reused after a failed final promotion.
    for entry in fs::read_dir(&release_dir)? {
        let path = entry?.path();
        if plain_directory(&path)
            && let Ok(record) = ready(&path, &release)
        {
            let ctx = context(args, &path, Some(&node))?;
            publish(&ctx, &record, &release, args)?;
            return Ok(ctx);
        }
    }
    println!(
        "Manifest trusted by independently pinned digest: {} ({})",
        release.id(),
        if args.development {
            "development candidate"
        } else {
            "production digest anchor"
        }
    );
    let download_start = Instant::now();
    let mut files = HashMap::new();
    let mut acquired = 0u64;
    for artifact in &release.artifacts {
        let expected = Expected {
            filename: artifact.filename.clone(),
            sha256: artifact.sha256.clone(),
            bytes: artifact.bytes,
        };
        let hit = cache.verify_cached(&expected).ok().flatten().is_some();
        let path = cache.obtain(
            &location(&trust.artifact_base, &artifact.filename)?,
            &expected,
        )?;
        if !hit {
            acquired += artifact.bytes;
        }
        files.insert(artifact.kind.clone(), path);
    }
    times.insert(
        "acquisition_seconds".into(),
        download_start.elapsed().as_secs_f64(),
    );
    let root = release_dir.join(&uuid::Uuid::new_v4().simple().to_string()[..16]);
    fs::create_dir(&root)?;
    // Persist exact trusted bytes before any execution, not a reserialized manifest.
    fs::write(root.join("release.json"), bytes)?;
    let record = prepare(&root, &release, &files, args, &mut times)?;
    let ctx = context(args, &root, Some(&node))?;
    ctx.prepare_state()?;
    let settings = ctx.settings()?;
    for path in [&settings.home, &settings.database] {
        ensure!(
            !config::resolved_location(path)?.starts_with(home.canonicalize()?),
            "Workspace/database must be outside all managed runtime and download directories"
        );
    }
    println!(
        "Migration boundary: existing offline backup rules apply; a forward database upgrade is not rolled back automatically"
    );
    let begin = Instant::now();
    publish(&ctx, &record, &release, args)?;
    times.insert(
        "registration_migration_seconds".into(),
        begin.elapsed().as_secs_f64(),
    );
    times.insert("total_seconds".into(), started.elapsed().as_secs_f64());
    let expanded: u64 = record.files.iter().map(|f| f.bytes).sum();
    config::write_json(
        &home.join("last-operation.json"),
        &json!({"operation":"provision","timings":times,"verified_acquired_bytes":acquired,"acquisition_kind":if trust.artifact_base.starts_with("https:"){"HTTPS"}else{"local-copy (not network throughput)"},"runtime_inventory_bytes":expanded,"runtime_root":ctx.repo}),
    )?;
    println!("Managed runtime ready. User workspace and historical runtimes retained.");
    Ok(ctx)
}
fn diagnostic(args: &Cli, base: &Path, home: &Path) -> Result<()> {
    println!(
        "Managed host: {}\nRuntime home: {}\nAcquisition: disabled for doctor",
        release::host_target()?,
        home.display()
    );
    let installed = selected(base, args)?;
    let binding = installed.managed_release.as_ref().unwrap();
    let bytes = fs::read(installed.repo.join("release.json"))?;
    let trust = if let Some(path) = &args.trust_file {
        Trust::load(path, args.managed.as_deref().unwrap(), args.development)?
    } else {
        Trust {
            schema_version: 1,
            application_version: binding.application_version.clone(),
            target: binding.target.clone(),
            manifest: release::ManifestLocation {
                location: installed
                    .repo
                    .join("release.json")
                    .to_string_lossy()
                    .into_owned(),
                sha256: binding.manifest_sha256.clone(),
                bytes: bytes.len() as u64,
            },
            artifact_base: installed.repo.to_string_lossy().into_owned(),
            allowed_hosts: vec![],
            development: binding.development,
        }
    };
    let release = Release::parse(&bytes, &trust)?;
    ready(&installed.repo, &release)?;
    let node = node(args, &release, base)?;
    println!(
        "Manifest: independently pinned {} digest; release {}\nManaged Python: {}",
        if args.development {
            "development"
        } else {
            "production"
        },
        release.application_version,
        config::venv_python(&installed.repo.join("env")).display()
    );
    for artifact in &release.artifacts {
        let path = home
            .join("downloads")
            .join(&artifact.sha256)
            .join(&artifact.filename);
        println!(
            "Artifact cache {}: {}",
            artifact.filename,
            if path.is_file()
                && fs::metadata(&path)?.len() == artifact.bytes
                && hash(&path)? == artifact.sha256
            {
                "verified"
            } else {
                "missing/corrupt (prepared runtime is independent)"
            }
        );
    }
    packaged_install::doctor(&context(args, &installed.repo, Some(&node))?)
}
pub fn run(args: &Cli) -> Result<()> {
    release::safe_filename(args.managed.as_deref().context("Missing managed release")?)?;
    let base = config::state_base()?;
    if args.development {
        ensure!(
            std::env::var_os("MLS_STATE_HOME").is_some(),
            "Development candidates require an explicit isolated MLS_STATE_HOME"
        );
    }
    let home = base.join(if args.development {
        "managed-dev-v1"
    } else {
        "managed-v1"
    });
    match &args.command {
        Action::Status | Action::Logs { .. } | Action::Abort => {
            let installed = selected(&base, args)?;
            let ctx = context(args, &installed.repo, None)?;
            match args.command {
                Action::Status => runtime::status(&ctx),
                Action::Abort => runtime::abort(&ctx),
                Action::Logs { follow, component } => logs::show(&ctx, follow, component),
                _ => unreachable!(),
            }
        }
        Action::Doctor => diagnostic(args, &base, &home),
        Action::Install | Action::Start => {
            fs::create_dir_all(&home)?;
            let home = home.canonicalize()?;
            let _lease = config::lock(&home.join("state/provision.lock"))?;
            // Existing operation locks remain authoritative for runtime and DB ownership.
            if let Ok(installed) =
                config::read_json::<Installation>(&base.join("packaged-v1/installation.json"))
            {
                let controls = context(args, &installed.repo, None)?;
                runtime::refuse_live_session(&controls)?;
            }
            if args.development && !base.join("packaged-v1/config.json").exists() {
                ensure!(
                    args.home.is_some() || std::env::var_os("MLSTUDIO_HOME").is_some(),
                    "Initial development provisioning requires explicit disposable --home"
                );
            }
            let ctx = provision(args, &base, &home)?;
            if matches!(args.command, Action::Start) {
                runtime::start(&ctx)
            } else {
                Ok(())
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn ready_inventory_detects_corruption_without_execution() {
        let root = std::env::temp_dir().join(format!("mls-ready-{}", uuid::Uuid::new_v4()));
        fs::create_dir_all(root.join("env")).unwrap();
        fs::write(root.join("env/python"), b"trusted").unwrap();
        let files = snapshot(&root).unwrap();
        verify_files(&root, &files).unwrap();
        fs::write(root.join("env/python"), b"tampered").unwrap();
        assert!(verify_files(&root, &files).is_err());
        fs::remove_dir_all(root).unwrap();
    }
    #[test]
    fn ready_inventory_rejects_additional_python_startup_files() {
        let root = std::env::temp_dir().join(format!("mls-extra-{}", uuid::Uuid::new_v4()));
        fs::create_dir_all(root.join("env/site-packages")).unwrap();
        fs::write(root.join("env/site-packages/expected.py"), b"trusted").unwrap();
        let files = snapshot(&root).unwrap();
        fs::write(
            root.join("env/site-packages/extra.pth"),
            b"import unexpected",
        )
        .unwrap();
        assert!(verify_files(&root, &files).is_err());
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn next_route_data_cache_is_mutable_but_server_code_is_not() {
        let root = std::env::temp_dir().join(format!("mls-route-cache-{}", uuid::Uuid::new_v4()));
        fs::create_dir_all(root.join("app/frontend/.next/server")).unwrap();
        let files = snapshot(&root).unwrap();
        let cache = root.join("app/frontend/.next/server/route-cache/APP_PAGE");
        fs::create_dir_all(&cache).unwrap();
        fs::write(cache.join("index.html"), b"rendered data").unwrap();
        verify_files(&root, &files).unwrap();
        fs::write(
            root.join("app/frontend/.next/server/extra.js"),
            b"unexpected",
        )
        .unwrap();
        assert!(verify_files(&root, &files).is_err());
        fs::remove_dir_all(root).unwrap();
    }

    #[cfg(unix)]
    #[test]
    fn dangling_frontend_cache_link_is_not_an_absent_cache() {
        let root = std::env::temp_dir().join(format!("mls-cache-link-{}", uuid::Uuid::new_v4()));
        fs::create_dir_all(root.join("app/frontend/.next/server")).unwrap();
        let files = snapshot(&root).unwrap();
        std::os::unix::fs::symlink(
            root.join("missing-target"),
            root.join("app/frontend/.next/server/route-cache"),
        )
        .unwrap();
        assert!(verify_files(&root, &files).is_err());
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn promotion_failure_preserves_previous_selection_and_os_lock_recovers() {
        let root = std::env::temp_dir().join(format!("mls-promote-{}", uuid::Uuid::new_v4()));
        fs::create_dir_all(&root).unwrap();
        let selected = root.join("installation.json");
        config::write_json(&selected, &serde_json::json!({"previous":"valid"})).unwrap();
        let before = fs::read(&selected).unwrap();
        let lock = config::lock(&root.join("install.lock")).unwrap();
        assert!(config::lock(&root.join("install.lock")).is_err());
        drop(lock);
        assert!(config::lock(&root.join("install.lock")).is_ok());
        let result = commit_selection(&selected, &serde_json::json!({"new":"ready"}), || {
            anyhow::bail!("injected promotion failure")
        });
        assert!(result.is_err());
        assert_eq!(before, fs::read(&selected).unwrap());
        fs::remove_dir_all(root).unwrap();
    }
}
