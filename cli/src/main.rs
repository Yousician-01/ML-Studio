mod acquire;
mod config;
mod extract;
mod install;
mod logs;
mod managed;
mod packaged;
mod packaged_install;
mod process;
mod release;
mod runtime;

use anyhow::Result;
use clap::{Parser, Subcommand};
use std::{path::PathBuf, sync::atomic::AtomicBool};

static STOP: AtomicBool = AtomicBool::new(false);

#[derive(Parser, Debug, Clone)]
#[command(version, about = "Install and manage the real local ML Studio servers")]
struct Cli {
    /// Checkout path (otherwise search ancestors or use the last installed checkout).
    #[arg(long, global = true)]
    repo: Option<PathBuf>,
    /// Explicit prepared packaged runtime (never interpreted as a source checkout).
    #[arg(long, global = true, conflicts_with = "repo")]
    runtime_root: Option<PathBuf>,
    /// Explicit immutable application release, provisioned from a trusted descriptor.
    #[arg(long, global = true, conflicts_with_all = ["repo", "runtime_root", "python"])]
    managed: Option<String>,
    /// Independently trusted descriptor binding release manifest hash, size and source.
    #[arg(long, global = true, requires = "managed")]
    trust_file: Option<PathBuf>,
    /// Never access the network (local artifacts and verified caches remain usable).
    #[arg(long, global = true, requires = "managed")]
    offline: bool,
    /// Explicit isolated development-candidate provisioning; never a production default.
    #[arg(long, global = true, requires = "managed")]
    development: bool,
    /// Additional trusted PEM certificate authorities for HTTPS provisioning.
    #[arg(long, global = true, requires = "managed")]
    ca_cert: Option<PathBuf>,
    /// Explicit workspace override. Existing backend environment/.env otherwise wins.
    #[arg(long, global = true)]
    home: Option<PathBuf>,
    /// Python prerequisite executable (>=3.12).
    #[arg(long, global = true)]
    python: Option<PathBuf>,
    /// Node prerequisite executable (>=22.13.0).
    #[arg(long, global = true)]
    node: Option<PathBuf>,
    #[command(subcommand)]
    command: Action,
}

#[derive(Subcommand, Debug, Clone)]
enum Action {
    /// Prepare dependencies, production frontend, and backed-up database migrations.
    Install,
    /// Run both production servers in the foreground; Ctrl+C stops both.
    Start,
    /// Safely request shutdown of the installation's live supervisor.
    Abort,
    /// Report installation, owned processes, readiness, and stale session state.
    Status,
    /// Show recent persistent server logs (following never stops the servers).
    Logs {
        #[arg(long)]
        follow: bool,
        #[arg(long, value_enum)]
        component: Option<logs::Component>,
    },
    /// Read-only prerequisite, configuration, schema, and runtime diagnostics.
    Doctor,
}

fn main() {
    if let Err(error) = run() {
        eprintln!("mls: {error:#}");
        std::process::exit(1);
    }
}

fn run() -> Result<()> {
    let args = Cli::parse();
    ctrlc::set_handler(|| STOP.store(true, std::sync::atomic::Ordering::SeqCst))?;
    if args.managed.is_some() {
        return managed::run(&args);
    }
    let context = config::Context::discover(&args)?;
    match args.command {
        Action::Install => install::run(&context),
        Action::Start => runtime::start(&context),
        Action::Abort => runtime::abort(&context),
        Action::Status => runtime::status(&context),
        Action::Logs { follow, component } => logs::show(&context, follow, component),
        Action::Doctor => install::doctor(&context),
    }
}

#[cfg(test)]
mod tests;
