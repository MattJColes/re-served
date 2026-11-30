"""Pieces the api and worker Fargate tasks share: images, database settings and logs."""

from pathlib import Path

from aws_cdk import aws_ecr_assets as ecr_assets
from aws_cdk import aws_ecs as ecs
from aws_cdk import aws_logs as logs
from aws_cdk import aws_rds as rds
from aws_cdk import aws_secretsmanager as secretsmanager
from constructs import Construct

from infra.data import DB_NAME

REPO_ROOT = Path(__file__).resolve().parent.parent

# Build context is the repo root (the images need services/ and the uv lock); keep the
# rest out so infra or test edits do not change the image hash.
_EXCLUDE = [
    ".git",
    ".github",
    ".venv",
    "**/__pycache__",
    ".pytest_cache",
    ".ruff_cache",
    "cdk.out",
    "node_modules",
    "infra",
    "tests",
]


def service_image(dockerfile: str) -> ecs.ContainerImage:
    """An ARM64 image asset from ``dockerfile`` (relative to the repo root)."""
    return ecs.ContainerImage.from_asset(
        str(REPO_ROOT),
        file=dockerfile,
        platform=ecr_assets.Platform.LINUX_ARM64,
        exclude=_EXCLUDE,
    )


def db_environment(db_instance: rds.IDatabaseInstance) -> dict[str, str]:
    """Non-secret ``DB_*`` settings (see ``services.shared.settings.Settings``)."""
    return {
        "DB_HOST": db_instance.db_instance_endpoint_address,
        "DB_PORT": db_instance.db_instance_endpoint_port,
        "DB_NAME": DB_NAME,
    }


def db_secrets(db_secret: secretsmanager.ISecret) -> dict[str, ecs.Secret]:
    """Credentials, injected by ECS from Secrets Manager at task start."""
    return {
        "DB_USER": ecs.Secret.from_secrets_manager(db_secret, "username"),
        "DB_PASSWORD": ecs.Secret.from_secrets_manager(db_secret, "password"),
    }


def container_options(scope: Construct, service: str) -> dict:
    """``add_container`` options both services share: logs, and a read-only root file
    system (pair it with ``writable_tmp``)."""
    log_group = logs.LogGroup(scope, "Logs", retention=logs.RetentionDays.ONE_MONTH)
    return {
        "logging": ecs.LogDrivers.aws_logs(stream_prefix=service, log_group=log_group),
        "readonly_root_filesystem": True,
    }


def writable_tmp(container: ecs.ContainerDefinition) -> None:
    """Mount an ephemeral task volume at /tmp, the only path the container may write.

    The Dockerfiles declare ``VOLUME /tmp``, so Fargate copies the image's /tmp (mode 1777)
    into the volume and the non-root user can write to it.
    """
    container.task_definition.add_volume(name="tmp")
    container.add_mount_points(
        ecs.MountPoint(container_path="/tmp", source_volume="tmp", read_only=False)
    )
