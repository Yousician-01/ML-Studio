//! Register an already prepared local runtime. No network/install/build fallback.
use crate::{
    config::{self, Context, Installation, Settings},
    install, runtime,
};
use anyhow::{Context as _, Result, ensure};
use std::{fs, path::PathBuf};

fn prepared(context: &Context) -> Result<(PathBuf, PathBuf, Settings)> {
    let package = context
        .packaged
        .as_ref()
        .context("A valid packaged manifest is required")?;
    let python = install::executable(&context.python())
        .context("Prepared Python interpreter missing; provisioning is not implemented")?;
    let node = install::executable(
        context
            .config
            .node
            .as_deref()
            .unwrap_or(std::path::Path::new("node")),
    )?;
    let node_version = config::checked_version(&node, "v", &[22, 13, 0])?;
    ensure!(
        node_version.split('.').next()
            == Some(format!("v{}", package.manifest.node_major).as_str()),
        "Node major differs from the packaged runtime contract"
    );
    let output = context.bridge_output("runtime")?;
    ensure!(
        output.status.success(),
        "Prepared backend could not be inspected; install the declared non-editable wheel before registration"
    );
    let identity: serde_json::Value = serde_json::from_slice(&output.stdout)?;
    ensure!(
        identity["python_version"].as_str() == Some(package.manifest.python.version.as_str()),
        "Python version differs from the manifest"
    );
    ensure!(
        identity["backend_version"].as_str() == Some(package.manifest.backend.version.as_str()),
        "Installed backend version differs from the manifest"
    );
    ensure!(
        identity["editable"].as_bool() == Some(false),
        "Packaged mode requires a non-editable backend wheel installation"
    );
    ensure!(
        identity["dependencies_ready"].as_bool() == Some(true),
        "Prepared backend dependencies are missing or incompatible; provisioning is not implemented"
    );
    let settings = context.settings()?;
    ensure!(
        settings.api_prefix == "/api/v1",
        "Packaged frontend supports only its declared /api/v1 endpoint; rebuild assets for another API prefix"
    );
    for path in [&settings.home, &settings.database] {
        ensure!(
            !config::resolved_location(path)?.starts_with(&package.root),
            "Workspace/database must remain outside the packaged runtime"
        );
    }
    Ok((python, node, settings))
}

pub fn register(context: &Context) -> Result<()> {
    register_with(context, None, || Ok(()))
}

pub fn register_with(
    context: &Context,
    binding: Option<config::ManagedBinding>,
    before_promote: impl FnOnce() -> Result<()>,
) -> Result<()> {
    context.prepare_state()?;
    let _operation = config::lock(&context.state.join("operation.lock"))?;
    runtime::refuse_live_session(context)?;
    runtime::ports_free_for(context.ports())?;
    let (python, node, settings) = prepared(context)?;
    if context.state.join("installation.json").exists() {
        let previous = context.installed()?;
        ensure!(
            previous.settings.home == settings.home
                && previous.settings.database == settings.database,
            "Packaged workspace/database selection changed. Preserve the existing state and choose a separate MLS_STATE_HOME for an intentional new installation"
        );
        ensure!(
            previous.settings.database.is_file(),
            "Previously registered database is missing; restore its configured location. Refusing to create an empty replacement"
        );
    }
    fs::create_dir_all(&settings.home)?;
    let _workspace = config::lock(&settings.home.join(".mls-runtime.lock"))?;
    let output = context.bridge_output("migrate")?;
    ensure!(
        output.status.success(),
        "Packaged migration/backup failed; no ready installation was registered. {}",
        String::from_utf8_lossy(&output.stderr).trim()
    );
    let result: serde_json::Value = serde_json::from_slice(&output.stdout)?;
    ensure!(result["ready"] == true, "Packaged database is not ready");
    let package = context.packaged.as_ref().unwrap();
    let installation = Installation {
        cli_version: env!("CARGO_PKG_VERSION").into(),
        repo: package.root.clone(),
        python: python.clone(),
        node: node.clone(),
        backend_hash: String::new(),
        frontend_hash: String::new(),
        build_id: fs::read_to_string(package.frontend_root.join(".next/BUILD_ID"))?,
        settings: settings.clone(),
        installed_at: config::now(),
        packaged_manifest: Some(package.manifest_sha256.clone()),
        managed_release: binding,
    };
    let mut saved = config::Config {
        home: Some(settings.home),
        python: context.config.python.clone(),
        node: Some(node),
    };
    if saved.python.is_some() {
        saved.python = Some(python);
    }
    // Revalidation may be repeated; keep unchanged records and timestamps intact.
    if let Ok(previous) = context.installed() {
        let mut previous_value = serde_json::to_value(&previous)?;
        previous_value["installed_at"] = installation.installed_at.into();
        let saved_config = config::read_json::<config::Config>(&context.state.join("config.json"));
        if previous_value == serde_json::to_value(&installation)?
            && saved_config.is_ok_and(|value| {
                serde_json::to_value(value).ok() == serde_json::to_value(&saved).ok()
            })
        {
            before_promote()?;
            println!("Prepared packaged runtime is already registered; state records unchanged.");
            return Ok(());
        }
    }
    // Resource readiness must succeed before changing either registration record.
    before_promote()?;
    let config_path = context.state.join("config.json");
    let previous_config = if config_path.exists() {
        Some(config::read_json::<config::Config>(&config_path)?)
    } else {
        None
    };
    config::write_json(&config_path, &saved)?;
    if let Err(error) = crate::managed::commit_selection(
        &context.state.join("installation.json"),
        &installation,
        || Ok(()),
    ) {
        // Compensate CLI metadata only. Database migrations are never downgraded.
        match previous_config {
            Some(previous) => config::write_json(&config_path, &previous)?,
            None => std::fs::remove_file(&config_path)?,
        }
        return Err(error);
    }
    println!(
        "Prepared packaged runtime registered. No pip/npm/build was invoked.\nNext: mls --runtime-root {} start",
        package.root.display()
    );
    Ok(())
}

pub fn verify(context: &Context) -> Result<Installation> {
    let installed = context.installed()?;
    let package = context
        .packaged
        .as_ref()
        .context("Packaged resources are unavailable")?;
    ensure!(
        installed.repo == package.root
            && installed.packaged_manifest.as_deref() == Some(package.manifest_sha256.as_str()),
        "Packaged root/manifest changed; validate and register the prepared runtime with install"
    );
    let (python, node, settings) = prepared(context)?;
    ensure!(
        installed.python == python
            && installed.node == node
            && installed.settings.home == settings.home
            && installed.settings.database == settings.database
            && installed.settings.api_prefix == settings.api_prefix,
        "Prepared interpreter, Node or effective workspace changed; explicit registration is required"
    );
    ensure!(
        fs::read_to_string(package.frontend_root.join(".next/BUILD_ID"))? == installed.build_id,
        "Standalone frontend BUILD_ID changed; register the coherent prepared runtime again"
    );
    let output = context.bridge_output("doctor")?;
    ensure!(
        output.status.success()
            && serde_json::from_slice::<serde_json::Value>(&output.stdout)?["ready"] == true,
        "Packaged database revisions are not ready; run doctor/install explicitly"
    );
    Ok(installed)
}

pub fn doctor(context: &Context) -> Result<()> {
    println!(
        "Packaged runtime: {}\nCLI state: {}",
        context.repo.display(),
        context.state.display()
    );
    let package = context
        .packaged
        .as_ref()
        .context("Packaged resources are unavailable")?;
    println!(
        "Application release: {}\nValidation: structural only; no authenticated artifact verification",
        package.manifest.application_version
    );
    let (_, _, settings) = prepared(context)?;
    println!(
        "Workspace: {}\nDatabase: {}",
        settings.home.display(),
        settings.database.display()
    );
    verify(context)?;
    runtime::status(context)?;
    if !runtime::has_live_supervisor(context) {
        runtime::ports_free_for(context.ports())?;
    }
    println!("Prepared runtime/resources/database: ready. No changes made.");
    Ok(())
}
