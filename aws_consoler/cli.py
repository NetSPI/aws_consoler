# -*- coding: utf-8 -*-
"""
Console script for aws_consoler.
Enhanced version with interactive features while maintaining backwards compatibility with NetSPI's original tool.
"""

from __future__ import annotations

import argparse
import configparser
import json
import logging
import os
import shutil
import subprocess
import sys
import webbrowser
from pathlib import Path
from typing import Iterable, Sequence
from urllib import error as urlerror, parse, request

import boto3
from botocore.credentials import Credentials as BotocoreCredentials
from botocore.exceptions import (
    BotoCoreError,
    NoCredentialsError,
    ProfileNotFound,
    UnauthorizedSSOTokenError,
    SSOTokenLoadError,
    ClientError,
)
from datetime import datetime, timezone
try:
    from requests.exceptions import HTTPError
except ImportError:
    # Fallback if requests not available (shouldn't happen with logic.py)
    class HTTPError(Exception):
        pass

# Import our logic module
from aws_consoler import logic

# Rich imports (optional - only used when not in verbose/plain mode)
try:
    from rich.console import Console as RichConsole
    from rich.live import Live as RichLive
    from rich.panel import Panel as RichPanel
    from rich.prompt import Confirm as RichConfirm, Prompt as RichPrompt
    from rich.table import Table as RichTable
    from rich.text import Text as RichText
    RICH_AVAILABLE = True
    Console = RichConsole
    Live = RichLive
    Panel = RichPanel
    Prompt = RichPrompt
    Confirm = RichConfirm
    Table = RichTable
    Text = RichText
except ImportError:
    RICH_AVAILABLE = False
    # Fallback for environments without rich
    class Console:
        def print(self, *args, **kwargs): 
            # Filter out Rich markup if present
            text = ' '.join(str(arg) for arg in args)
            # Simple regex to remove Rich markup
            import re
            text = re.sub(r'\[[^\]]+\]', '', text)
            print(text)
        def status(self, *args, **kwargs): 
            return self
        def __enter__(self): return self
        def __exit__(self, *args): pass
    class Live:
        def __init__(self, *args, **kwargs): pass
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def update(self, *args): pass
    class Panel: pass
    class Prompt:
        @staticmethod
        def ask(*args, **kwargs): return input(*args)
    class Confirm:
        @staticmethod
        def ask(*args, **kwargs): return input(*args).lower() in ('y', 'yes')
    class Table:
        def __init__(self, *args, **kwargs): self.rows = []
        def add_column(self, *args, **kwargs): pass
        def add_row(self, *args, **kwargs): self.rows.append(args)
    class Text: pass

FEDERATION_ENDPOINT = "https://signin.aws.amazon.com/federation"
DEFAULT_DURATION_SECONDS = 12 * 60 * 60  # 12 hours
DEFAULT_ISSUER = "consoler.local"  # Match NetSPI default
AWS_CONFIG_PATH = Path(os.environ.get("AWS_CONFIG_FILE", "~/.aws/config")).expanduser()

# Initialize console (will use Rich if available, otherwise plain)
console = Console() if RICH_AVAILABLE else Console()

LOG_FORMAT = "%(asctime)s [%(name)s] %(levelname)s: %(message)s"

# Common AWS services with their console URLs
AWS_SERVICES = {
    "EC2": "https://console.aws.amazon.com/ec2/v2/home",
    "S3": "https://s3.console.aws.amazon.com/s3/home",
    "Lambda": "https://console.aws.amazon.com/lambda/home",
    "CloudWatch": "https://console.aws.amazon.com/cloudwatch/home",
    "IAM": "https://console.aws.amazon.com/iamv2/home",
    "VPC": "https://console.aws.amazon.com/vpc/home",
    "RDS": "https://console.aws.amazon.com/rds/home",
    "DynamoDB": "https://console.aws.amazon.com/dynamodbv2/home",
    "ECS": "https://console.aws.amazon.com/ecs/v2/home",
    "EKS": "https://console.aws.amazon.com/eks/home",
    "SNS": "https://console.aws.amazon.com/sns/v3/home",
    "SQS": "https://console.aws.amazon.com/sqs/v2/home",
    "API Gateway": "https://console.aws.amazon.com/apigateway/main",
    "CloudFormation": "https://console.aws.amazon.com/cloudformation/home",
    "Route 53": "https://console.aws.amazon.com/route53/v2/home",
    "CodePipeline": "https://console.aws.amazon.com/codesuite/codepipeline/home",
    "CodeBuild": "https://console.aws.amazon.com/codesuite/codebuild/home",
    "Secrets Manager": "https://console.aws.amazon.com/secretsmanager/home",
    "Systems Manager": "https://console.aws.amazon.com/systems-manager/home",
    "CloudFront": "https://console.aws.amazon.com/cloudfront/v3/home",
}

# Common AWS regions
AWS_REGIONS = [
    "us-east-1",  # N. Virginia
    "us-east-2",  # Ohio
    "us-west-1",  # N. California
    "us-west-2",  # Oregon
    "eu-west-1",  # Ireland
    "eu-west-2",  # London
    "eu-west-3",  # Paris
    "eu-central-1",  # Frankfurt
    "ap-southeast-1",  # Singapore
    "ap-southeast-2",  # Sydney
    "ap-northeast-1",  # Tokyo
    "ap-south-1",  # Mumbai
    "ca-central-1",  # Canada
    "sa-east-1",  # São Paulo
]


def open_console(
    profile_name: str | None,
    duration_seconds: int,
    issuer: str,
    destination: str | None,
    echo_to_stdout: bool,
    open_browser: bool,
    browser: str | None,
    copy_to_clipboard: bool,
    auto_sso_login: bool,
    interactive: bool = True,
) -> str:
    """Create an AWS console sign-in URL, optionally open or print it."""
    # Suppress botocore warnings during console opening
    botocore_logger = logging.getLogger("botocore")
    original_level = botocore_logger.level
    botocore_logger.setLevel(logging.ERROR)
    
    try:
        with console.status("[bold blue]Connecting to AWS...", spinner="dots"):
            session = _create_session(profile_name)
            credentials, session = _resolve_credentials(
                session, profile_name, auto_sso_login=auto_sso_login
            )
            account, arn, user_id, session = _get_identity(
                session, profile_name, auto_sso_login=auto_sso_login
            )
            # Refresh credentials from the potentially refreshed session
            credentials = session.get_credentials()
            if not credentials:
                raise RuntimeError("Failed to get credentials after SSO refresh")
            region = session.region_name or "us-east-1"
    finally:
        botocore_logger.setLevel(original_level)

    # Show account information
    _display_account_info(profile_name or "default", account, arn, user_id, region)

    # Interactive destination selection if not provided
    if not destination and interactive and sys.stdin.isatty() and not echo_to_stdout:
        destination = _interactive_destination_selection(account, region)

    url_credentials = {
        "sessionId": credentials.access_key,
        "sessionKey": credentials.secret_key,
        "sessionToken": credentials.token,
    }

    with console.status("[bold blue]Generating sign-in URL...", spinner="dots"):
        signin_token = _get_signin_token(url_credentials, duration_seconds)
        login_url = _build_login_url(
            signin_token,
            account,
            destination or f"https://console.aws.amazon.com/?account={account}",
            issuer,
        )

    if echo_to_stdout:
        console.print(login_url)
    if copy_to_clipboard:
        _copy_to_clipboard(login_url)
        console.print("[green]✓[/green] Copied sign-in URL to clipboard.")
    if open_browser:
        if interactive and sys.stdin.isatty():
            if not Confirm.ask("\n[bold]Open AWS Console in browser?", default=True):
                console.print("[yellow]Cancelled.[/yellow]")
                return login_url
        _open_browser(login_url, browser)
        console.print(f"\n[green]✓[/green] Opened AWS console for account [bold]{account}[/bold]")

    return login_url


def _display_account_info(profile: str, account: str, arn: str, user_id: str, region: str) -> None:
    """Display formatted account information."""
    table = Table(show_header=False, box=None, padding=(0, 2))
    table.add_row("[bold cyan]Profile:[/bold cyan]", profile)
    table.add_row("[bold cyan]Account:[/bold cyan]", f"[bold]{account}[/bold]")
    table.add_row("[bold cyan]Region:[/bold cyan]", region)
    table.add_row("[bold cyan]ARN:[/bold cyan]", arn)
    table.add_row("[bold cyan]User ID:[/bold cyan]", user_id)
    
    if RICH_AVAILABLE:
        console.print()
        panel = Panel(table, title="[bold green]AWS Account Information[/bold green]", border_style="green")
        console.print(panel)
        console.print()
    else:
        # Plain output fallback
        print(f"\nAWS Account Information:")
        for row in table.rows:
            if len(row) >= 2:
                print(f"  {row[0]}: {row[1]}")
        print()


def _interactive_destination_selection(account: str, region: str) -> str | None:
    """Interactively select a destination URL."""
    console.print("[bold]Where would you like to go?[/bold]")
    console.print()
    
    options = [
        ("Home", f"https://console.aws.amazon.com/?account={account}"),
        ("Service", None),  # Will prompt for service
        ("Custom URL", None),  # Will prompt for URL
    ]
    
    table = Table(show_header=False, box=None)
    for idx, (label, _) in enumerate(options, start=1):
        table.add_row(f"[cyan]{idx}.[/cyan]", label)
    table.add_row("[cyan]0.[/cyan]", "[dim]Cancel[/dim]")
    
    console.print(table)
    console.print()
    
    choice = Prompt.ask("Select destination", default="1")
    
    if choice == "0":
        return None
    elif choice == "1":
        return f"https://console.aws.amazon.com/?account={account}"
    elif choice == "2":
        return _interactive_service_selection(account, region)
    elif choice == "3":
        url = Prompt.ask("Enter console URL")
        return url if url else None
    else:
        return f"https://console.aws.amazon.com/?account={account}"


def _interactive_service_selection(account: str, region: str) -> str | None:
    """Interactively select an AWS service."""
    console.print()
    console.print("[bold]Select an AWS service:[/bold]")
    console.print()
    
    services = list(AWS_SERVICES.items())
    table = Table(show_header=False, box=None)
    
    # Display services in a 2-column layout
    for i in range(0, len(services), 2):
        row = []
        for j in range(2):
            if i + j < len(services):
                name, _ = services[i + j]
                idx = i + j + 1
                row.append(f"[cyan]{idx:2d}.[/cyan] {name}")
            else:
                row.append("")
        table.add_row(*row)
    
    table.add_row("[cyan] 0.[/cyan] [dim]Cancel[/dim]", "")
    console.print(table)
    console.print()
    
    choice = Prompt.ask("Select service", default="1")
    
    if choice == "0":
        return None
    
    try:
        idx = int(choice) - 1
        if 0 <= idx < len(services):
            service_name, service_url = services[idx]
            # Add region parameter if the service supports it
            if region and region != "us-east-1":
                if "?" in service_url:
                    service_url += f"&region={region}"
                else:
                    service_url += f"?region={region}"
            console.print(f"[green]Selected:[/green] {service_name}")
            return service_url
    except ValueError:
        pass
    
    return f"https://console.aws.amazon.com/?account={account}"


def _get_signin_token(
    url_credentials: dict[str, str], duration_seconds: int
) -> str:
    """Exchange AWS credentials for a federation sign-in token."""
    params = [
        ("Action", "getSigninToken"),
        ("DurationSeconds", str(duration_seconds)),
        ("Session", json.dumps(url_credentials)),
    ]
    query = "?" + "&".join(f"{key}={parse.quote_plus(value)}" for key, value in params)
    request_url = FEDERATION_ENDPOINT + query

    try:
        with request.urlopen(request_url) as response:
            if response.status != 200:
                raise RuntimeError("Failed to retrieve federation token")
            return json.loads(response.read())["SigninToken"]
    except urlerror.URLError as exc:
        raise RuntimeError("Failed to reach AWS federation endpoint") from exc


def _build_login_url(
    signin_token: str, account: str, destination: str, issuer: str
) -> str:
    """Construct the final AWS console login URL."""
    encoded_destination = parse.quote_plus(destination)
    params = [
        ("Action", "login"),
        ("Destination", encoded_destination),
        ("SigninToken", signin_token),
        ("Issuer", parse.quote_plus(issuer)),
    ]
    query = "?" + "&".join(f"{key}={value}" for key, value in params)
    return FEDERATION_ENDPOINT + query


def _create_session(profile_name: str | None) -> boto3.Session:
    try:
        return boto3.Session(profile_name=profile_name)
    except ProfileNotFound as exc:
        raise RuntimeError(f"AWS profile '{profile_name}' was not found") from exc


def _resolve_credentials(
    session: boto3.Session,
    profile_name: str | None,
    *,
    auto_sso_login: bool,
) -> tuple[BotocoreCredentials, boto3.Session]:
    """Fetch credentials, optionally prompting SSO login on demand."""
    try:
        credentials = session.get_credentials()
        if not credentials:
            raise NoCredentialsError
        return credentials, session
    except (UnauthorizedSSOTokenError, SSOTokenLoadError) as exc:
        if not profile_name:
            raise RuntimeError(
                "SSO session expired or token not found.\n"
                "Please run: [bold]aws sso login[/bold]"
            ) from None
        if not auto_sso_login or not _profile_requires_sso(profile_name):
            raise RuntimeError(
                f"Profile '{profile_name}' requires an active SSO session.\n"
                f"Run: [bold]aws sso login --profile {profile_name}[/bold]"
            ) from None
        # Try to auto-login
        try:
            _run_sso_login(profile_name)
            refreshed_session = _create_session(profile_name)
            credentials = refreshed_session.get_credentials()
            if not credentials:
                raise RuntimeError(
                    f"SSO login succeeded but credentials for '{profile_name}' were not found.\n"
                    f"Please try running: [bold]aws sso login --profile {profile_name}[/bold]"
                )
            return credentials, refreshed_session
        except Exception as login_exc:
            raise RuntimeError(
                f"Failed to automatically refresh SSO session for '{profile_name}'.\n"
                f"Please run manually: [bold]aws sso login --profile {profile_name}[/bold]\n"
                f"Error: {login_exc}"
            ) from None
    except (BotoCoreError, NoCredentialsError) as exc:
        error_msg = str(exc)
        if "expired" in error_msg.lower() or "invalid" in error_msg.lower():
            if profile_name:
                raise RuntimeError(
                    f"Credentials expired or invalid for profile '{profile_name}'.\n"
                    f"Please refresh: [bold]aws sso login --profile {profile_name}[/bold]"
                ) from None
            raise RuntimeError(
                "AWS credentials expired or invalid.\n"
                "Please refresh your credentials or run: [bold]aws sso login[/bold]"
            ) from None
        raise RuntimeError(f"Cannot locate AWS credentials: {error_msg}") from exc


def _get_identity(
    session: boto3.Session,
    profile_name: str | None = None,
    *,
    auto_sso_login: bool = False,
) -> tuple[str, str, str, boto3.Session]:
    """Get AWS account identity with improved error handling and auto SSO login.
    
    Returns:
        Tuple of (account_id, arn, user_id, session). The session may be refreshed
        if auto-login occurred.
    """
    sts = session.client("sts")
    try:
        identity = sts.get_caller_identity()
        return identity["Account"], identity["Arn"], identity.get("UserId", "N/A"), session
    except (UnauthorizedSSOTokenError, SSOTokenLoadError) as exc:
        # Try auto-login if enabled and we have a profile
        if auto_sso_login and profile_name and _profile_requires_sso(profile_name):
            try:
                console.print(f"[yellow]SSO session expired. Refreshing...[/yellow]")
                _run_sso_login(profile_name)
                # Create a new session and retry
                refreshed_session = _create_session(profile_name)
                refreshed_sts = refreshed_session.client("sts")
                identity = refreshed_sts.get_caller_identity()
                console.print("[green]✓[/green] SSO session refreshed successfully")
                return identity["Account"], identity["Arn"], identity.get("UserId", "N/A"), refreshed_session
            except Exception as login_exc:
                # Auto-login failed, provide helpful error
                profile_str = f" for profile '{profile_name}'" if profile_name else ""
                if isinstance(exc, SSOTokenLoadError) and "does not exist" in str(exc):
                    raise RuntimeError(
                        f"SSO token not found{profile_str}.\n"
                        f"Auto-login failed: {login_exc}\n"
                        f"Please run manually: [bold]aws sso login --profile {profile_name}[/bold]"
                    )
                raise RuntimeError(
                    f"SSO session expired{profile_str}.\n"
                    f"Auto-login failed: {login_exc}\n"
                    f"Please run manually: [bold]aws sso login --profile {profile_name}[/bold]"
                )
        # Auto-login not enabled or not an SSO profile
        profile_str = f" for profile '{profile_name}'" if profile_name else ""
        if isinstance(exc, SSOTokenLoadError) and "does not exist" in str(exc):
            raise RuntimeError(
                f"SSO token not found{profile_str}. Run:\n"
                f"  [bold]aws sso login --profile {profile_name or 'PROFILE'}[/bold]"
            )
        raise RuntimeError(
            f"SSO session expired{profile_str}. Run:\n"
            f"  [bold]aws sso login --profile {profile_name or 'PROFILE'}[/bold]"
        )
    except ClientError as exc:
        error_code = exc.response.get("Error", {}).get("Code", "Unknown")
        if error_code == "InvalidClientTokenId":
            raise RuntimeError(
                "Invalid AWS credentials. Please check your access key ID and secret access key."
            )
        elif error_code == "SignatureDoesNotMatch":
            raise RuntimeError(
                "AWS credentials signature mismatch. Please verify your secret access key."
            )
        else:
            raise RuntimeError(f"AWS API error ({error_code}): {exc}")
    except NoCredentialsError:
        raise RuntimeError(
            "No AWS credentials found. Please configure your AWS credentials:\n"
            "  - Set up a profile: [bold]aws configure --profile PROFILE[/bold]\n"
            "  - Or set environment variables: AWS_ACCESS_KEY_ID, AWS_SECRET_ACCESS_KEY"
        )
    except BotoCoreError as exc:
        error_msg = str(exc)
        if "expired" in error_msg.lower() or "invalid" in error_msg.lower():
            profile_str = f" for profile '{profile_name}'" if profile_name else ""
            raise RuntimeError(
                f"Credentials expired or invalid{profile_str}.\n"
                f"Please refresh your credentials or run:\n"
                f"  [bold]aws sso login --profile {profile_name or 'PROFILE'}[/bold]"
            )
        raise RuntimeError(f"Unable to determine AWS account identity: {error_msg}")


def _profile_requires_sso(profile_name: str) -> bool:
    config = _load_config()
    section = _profile_section_name(profile_name)
    if not config.has_section(section):
        return False
    return all(
        config.has_option(section, option)
        for option in ("sso_start_url", "sso_region", "sso_account_id", "sso_role_name")
    )


def _load_config() -> configparser.ConfigParser:
    parser = configparser.ConfigParser()
    parser.read(AWS_CONFIG_PATH)
    return parser


def _profile_section_name(profile_name: str) -> str:
    return "default" if profile_name == "default" else f"profile {profile_name}"


def _run_sso_login(profile_name: str, quiet: bool = False) -> None:
    """Run AWS SSO login for the given profile."""
    aws_cli = shutil.which("aws")
    if not aws_cli:
        raise RuntimeError(
            "AWS CLI is required to refresh SSO credentials but was not found in PATH."
        )
    if not quiet:
        console.print(f"[yellow]Refreshing SSO session for '{profile_name}'...[/yellow]")
    try:
        # Run with check=True to raise on failure
        result = subprocess.run(
            [aws_cli, "sso", "login", "--profile", profile_name],
            check=True,
            capture_output=False,  # Let user see the SSO login flow
        )
        if not quiet:
            console.print("[green]✓[/green] SSO login successful")
    except subprocess.CalledProcessError as exc:
        error_msg = f"`aws sso login --profile {profile_name}` failed"
        if exc.returncode:
            error_msg += f" with exit code {exc.returncode}"
        raise RuntimeError(error_msg) from exc
    except FileNotFoundError:
        raise RuntimeError(
            "AWS CLI not found. Please install AWS CLI to use SSO profiles."
        )


def _copy_to_clipboard(value: str) -> None:
    if sys.platform == "darwin":
        subprocess.run(["pbcopy"], input=value.encode("utf-8"), check=True)
    elif sys.platform.startswith("linux"):
        for cmd in ("xclip -selection clipboard", "xsel --clipboard"):
            parts = cmd.split()
            if shutil.which(parts[0]):
                subprocess.run(parts, input=value.encode("utf-8"), check=True)
                return
        raise RuntimeError("Install xclip or xsel to use --copy on Linux.")
    elif sys.platform.startswith("win"):
        subprocess.run(["clip"], input=value.encode("utf-8"), check=True)
    else:
        raise RuntimeError("Clipboard copy not supported on this platform.")


def _open_browser(url: str, browser: str | None) -> None:
    if browser:
        webbrowser.get(browser).open(url)
    else:
        webbrowser.open(url)


def _list_profiles() -> list[str]:
    base_session = boto3.Session()
    profiles = list(dict.fromkeys(base_session.available_profiles or []))
    if "default" not in profiles:
        profiles.insert(0, "default")
    return profiles


def _get_profile_account_info(profile_name: str, check_live: bool = False) -> dict[str, str] | None:
    """Try to get account info for a profile, optionally with live credential check."""
    try:
        session = boto3.Session(profile_name=profile_name)
        config = _load_config()
        section = _profile_section_name(profile_name)
        
        info = {}
        if config.has_section(section):
            if config.has_option(section, "sso_account_id"):
                info["account_id"] = config.get(section, "sso_account_id")
            if config.has_option(section, "region"):
                info["region"] = config.get(section, "region")
            if config.has_option(section, "sso_role_name"):
                info["role"] = config.get(section, "sso_role_name")
                info["permissions"] = config.get(section, "sso_role_name")
        
        # If checking live, try to get actual account and permissions
        if check_live:
            try:
                credentials = session.get_credentials()
                if credentials:
                    sts = session.client("sts")
                    identity = sts.get_caller_identity()
                    info["account_id"] = identity["Account"]
                    info["live"] = "✓"
                    
                    # Try to detect permissions
                    try:
                        detected_perms = _detect_permissions(session, identity["Arn"])
                        if detected_perms != "Unknown":
                            info["permissions"] = detected_perms
                    except Exception:
                        pass
            except Exception:
                info["live"] = "✗"
        
        return info if info else None
    except Exception:
        return None


def _detect_permissions(session: boto3.Session, arn: str) -> str:
    """Try to detect what permissions/role a profile has."""
    permissions = []
    
    # For SSO profiles, check config first
    config = _load_config()
    # Try to extract profile name from session
    try:
        profile_name = session.profile_name
        if profile_name:
            section = _profile_section_name(profile_name)
            if config.has_section(section) and config.has_option(section, "sso_role_name"):
                role_name = config.get(section, "sso_role_name")
                permissions.append(role_name)
    except Exception:
        pass
    
    # Parse ARN to understand the identity type
    if ":assumed-role/" in arn:
        # Extract role name from assumed role ARN
        # Format: arn:aws:sts::account:assumed-role/role-name/session-name
        parts = arn.split("/")
        if len(parts) >= 2:
            role_part = parts[-2]  # Role name is before session name
            # Check for common admin patterns
            if "Admin" in role_part or "Administrator" in role_part:
                permissions.append("AdministratorAccess")
            elif "PowerUser" in role_part:
                permissions.append("PowerUserAccess")
            elif "ReadOnly" in role_part:
                permissions.append("ReadOnlyAccess")
            else:
                permissions.append(role_part)
    elif ":user/" in arn:
        # IAM user - try to get attached policies
        try:
            iam = session.client("iam")
            user_name = arn.split("/")[-1]
            
            # Get attached user policies
            try:
                attached = iam.list_attached_user_policies(UserName=user_name)
                for policy in attached.get("AttachedPolicies", []):
                    policy_name = policy.get("PolicyName", "")
                    if "Admin" in policy_name:
                        permissions.append("AdministratorAccess")
                    elif "PowerUser" in policy_name:
                        permissions.append("PowerUserAccess")
                    elif "ReadOnly" in policy_name:
                        permissions.append("ReadOnlyAccess")
                    else:
                        permissions.append(policy_name)
            except Exception:
                pass
            
            # Get user groups and their policies
            try:
                groups = iam.get_groups_for_user(UserName=user_name)
                for group in groups.get("Groups", []):
                    group_name = group.get("GroupName", "")
                    if "Admin" in group_name:
                        permissions.append("AdministratorAccess")
                    elif "PowerUser" in group_name:
                        permissions.append("PowerUserAccess")
                    elif "ReadOnly" in group_name:
                        permissions.append("ReadOnlyAccess")
            except Exception:
                pass
        except Exception:
            # Don't fail if we can't check IAM
            pass
    elif ":role/" in arn:
        # IAM role (not assumed)
        try:
            role_name = arn.split("/")[-1]
            if "Admin" in role_name or "Administrator" in role_name:
                permissions.append("AdministratorAccess")
            elif "PowerUser" in role_name:
                permissions.append("PowerUserAccess")
            elif "ReadOnly" in role_name:
                permissions.append("ReadOnlyAccess")
            else:
                permissions.append(role_name)
        except Exception:
            pass
    
    # Remove duplicates and return
    unique_perms = list(dict.fromkeys(permissions))
    if unique_perms:
        return ", ".join(unique_perms[:2])  # Limit to 2 to keep it concise
    return "Unknown"


def _get_profile_status(profile_name: str, check_live: bool = True) -> dict[str, str | datetime | None]:
    """Get comprehensive status information for a profile."""
    # Suppress botocore warnings during status checks to keep output clean
    botocore_logger = logging.getLogger("botocore")
    original_level = botocore_logger.level
    botocore_logger.setLevel(logging.ERROR)  # Only show errors, not warnings
    
    try:
        status = {
            "exists": False,
            "sso": False,
            "credentials_available": False,
            "credentials_valid": False,
            "live": False,
            "account": "?",
            "region": "?",
            "role": "?",
            "permissions": "?",
            "error": None,
            "expiration": None,
        }
        
        try:
            config = _load_config()
            section = _profile_section_name(profile_name)
            
            if config.has_section(section):
                status["exists"] = True
                status["sso"] = _profile_requires_sso(profile_name)
                
                if config.has_option(section, "region"):
                    status["region"] = config.get(section, "region")
                if config.has_option(section, "sso_account_id"):
                    status["account"] = config.get(section, "sso_account_id")
                if config.has_option(section, "sso_role_name"):
                    status["role"] = config.get(section, "sso_role_name")
                    status["permissions"] = config.get(section, "sso_role_name")
                
                # Try to get credentials and test them
                try:
                    session = boto3.Session(profile_name=profile_name)
                    credentials = session.get_credentials()
                    
                    if credentials:
                        status["credentials_available"] = True
                        
                        # Check expiration if available
                        expiry = getattr(credentials, 'expiry_time', None)
                        if expiry:
                            status["expiration"] = expiry
                        
                        # Test credentials by getting identity (STS get-caller-identity)
                        if check_live:
                            try:
                                sts = session.client("sts")
                                identity = sts.get_caller_identity()
                                status["credentials_valid"] = True
                                status["live"] = True
                                status["account"] = identity["Account"]
                                status["arn"] = identity["Arn"]
                                status["user_id"] = identity.get("UserId", "N/A")
                                
                                # Detect permissions
                                try:
                                    detected_perms = _detect_permissions(session, identity["Arn"])
                                    if detected_perms != "Unknown":
                                        status["permissions"] = detected_perms
                                except Exception:
                                    pass  # Don't fail if permission detection fails
                                    
                            except Exception as e:
                                status["error"] = str(e)
                                status["credentials_valid"] = False
                                status["live"] = False
                        else:
                            # Just check if credentials exist, don't validate
                            status["credentials_valid"] = True
                            status["live"] = False
                            
                except UnauthorizedSSOTokenError:
                    status["error"] = "SSO session expired"
                    status["live"] = False
                except (BotoCoreError, NoCredentialsError) as e:
                    status["error"] = str(e)
                    status["live"] = False
                    
        except Exception as e:
            status["error"] = str(e)
            status["live"] = False
        
        return status
    finally:
        # Restore original logging level
        botocore_logger.setLevel(original_level)


def _display_profile_details(profile_name: str) -> None:
    """Display detailed information about a profile."""
    console.print()
    console.print(f"[bold]Profile Details:[/bold] [cyan]{profile_name}[/cyan]")
    console.print()
    
    with console.status("[bold blue]Analyzing profile...", spinner="dots"):
        status = _get_profile_status(profile_name)
        config = _load_config()
        section = _profile_section_name(profile_name)
    
    if not status["exists"]:
        console.print("[red]✗ Profile not found in AWS config[/red]")
        return
    
    # Build details table
    table = Table(show_header=False, box=None, padding=(0, 2))
    
    # Basic info
    table.add_row("[bold cyan]Profile Name:[/bold cyan]", profile_name)
    table.add_row("[bold cyan]Type:[/bold cyan]", 
                  "[yellow]SSO[/yellow]" if status["sso"] else "[green]IAM[/green]")
    table.add_row("[bold cyan]Region:[/bold cyan]", str(status["region"]))
    
    if status["sso"]:
        table.add_row("[bold cyan]SSO Account:[/bold cyan]", str(status["account"]))
        table.add_row("[bold cyan]SSO Role:[/bold cyan]", str(status["role"]))
    
    # Credentials status
    console.print()
    if status["credentials_available"]:
        if status["credentials_valid"]:
            table.add_row("[bold cyan]Credentials:[/bold cyan]", "[green]✓ Valid & Live[/green]")
            table.add_row("[bold cyan]Account ID:[/bold cyan]", str(status.get("account", "?")))
            table.add_row("[bold cyan]ARN:[/bold cyan]", str(status.get("arn", "?")))
            table.add_row("[bold cyan]User ID:[/bold cyan]", str(status.get("user_id", "?")))
            if status.get("permissions") and status["permissions"] != "?":
                table.add_row("[bold cyan]Permissions:[/bold cyan]", str(status.get("permissions", "?")))
            
            expiration = status.get("expiration")
            if expiration and isinstance(expiration, datetime):
                # Handle timezone-aware and naive datetimes
                exp_time: datetime = expiration
                if exp_time.tzinfo:
                    now = datetime.now(timezone.utc)
                else:
                    now = datetime.now()
                
                if exp_time > now:
                    time_left = exp_time - now
                    time_str = str(time_left).split('.')[0]  # Remove microseconds
                    table.add_row("[bold cyan]Expires:[/bold cyan]", 
                                f"[green]{exp_time.strftime('%Y-%m-%d %H:%M:%S')}[/green] "
                                f"([dim]{time_str} remaining[/dim])")
                else:
                    table.add_row("[bold cyan]Expires:[/bold cyan]", 
                                f"[red]{exp_time.strftime('%Y-%m-%d %H:%M:%S')}[/red] [red](EXPIRED)[/red]")
        else:
            table.add_row("[bold cyan]Credentials:[/bold cyan]", "[yellow]⚠ Available but invalid[/yellow]")
            if status["error"]:
                table.add_row("[bold cyan]Error:[/bold cyan]", f"[red]{status['error']}[/red]")
    else:
        table.add_row("[bold cyan]Credentials:[/bold cyan]", "[red]✗ Not available[/red]")
        if status["error"]:
            table.add_row("[bold cyan]Error:[/bold cyan]", f"[red]{status['error']}[/red]")
    
    # Config details
    if config.has_section(section):
        console.print()
        console.print("[bold]Configuration:[/bold]")
        config_table = Table(show_header=True, header_style="bold cyan", box=None)
        config_table.add_column("Key", style="cyan")
        config_table.add_column("Value", style="dim")
        
        for key, value in config.items(section):
            if key not in ("sso_account_id", "sso_role_name", "region"):  # Already shown
                config_table.add_row(key, value)
        
        if len(config_table.rows) > 0:
            console.print(config_table)
    
    if RICH_AVAILABLE:
        console.print()
        panel = Panel(table, title="[bold green]Profile Information[/bold green]", border_style="green")
        console.print(panel)
    else:
        # Plain output fallback
        print(f"\nProfile Information:")
        for row in table.rows:
            if len(row) >= 2:
                print(f"  {row[0]}: {row[1]}")


def _test_profile_connectivity(profile_name: str) -> bool:
    """Test if a profile can successfully connect to AWS."""
    try:
        with console.status(f"[bold blue]Testing profile '{profile_name}'...", spinner="dots"):
            session = boto3.Session(profile_name=profile_name)
            sts = session.client("sts")
            identity = sts.get_caller_identity()
            
            # Try to detect permissions
            permissions = "?"
            try:
                detected_perms = _detect_permissions(session, identity["Arn"])
                if detected_perms != "Unknown":
                    permissions = detected_perms
            except Exception:
                pass
            
        console.print(f"[green]✓[/green] Profile '{profile_name}' is [bold green]valid & live[/bold green]")
        console.print(f"   Account: [bold]{identity['Account']}[/bold]")
        console.print(f"   ARN: {identity['Arn']}")
        if permissions != "?":
            console.print(f"   Permissions: [cyan]{permissions}[/cyan]")
        return True
    except UnauthorizedSSOTokenError:
        console.print(f"[yellow]⚠[/yellow] Profile '{profile_name}' requires SSO login")
        return False
    except Exception as e:
        console.print(f"[red]✗[/red] Profile '{profile_name}' [bold red]failed[/bold red]: {e}")
        return False


def _interactive_profile_management() -> None:
    """Interactive profile management menu."""
    profiles = _list_profiles()
    
    if not profiles:
        console.print("[red]No profiles found[/red]")
        return
    
    while True:
        console.print()
        console.print("[bold]Profile Management[/bold]")
        console.print()
        
        # Store profile data as we check them
        profile_data: dict[str, dict] = {}
        
        # Show loading spinner and progressively update
        with Live(_build_profile_table(profiles, profile_data), console=console, refresh_per_second=10) as live:
            # Check each profile and update the table
            for name in profiles:
                status = _get_profile_status(name, check_live=True)
                profile_data[name] = status
                live.update(_build_profile_table(profiles, profile_data))
        
        # Build final table with management action rows
        table = Table(show_header=True, header_style="bold cyan")
        table.add_column("#", style="cyan", width=4)
        table.add_column("Profile", style="bold")
        table.add_column("Account", style="dim")
        table.add_column("Region", style="dim")
        table.add_column("Type", style="dim")
        table.add_column("Live", style="dim", width=6)
        table.add_column("Permissions", style="dim")
        
        for idx, name in enumerate(profiles, start=1):
            status = profile_data[name]
            account = str(status.get("account", "?"))
            region = str(status.get("region", "?"))
            is_sso = status.get("sso", False)
            ptype = "[yellow]SSO[/yellow]" if is_sso else "[green]IAM[/green]"
            
            if status.get("live", False):
                live_status = "[green]✓[/green]"
            elif status.get("credentials_available", False):
                live_status = "[yellow]⚠[/yellow]"
            else:
                live_status = "[red]✗[/red]"
            
            perms = str(status.get("permissions", "?"))
            if len(perms) > 20:
                perms = perms[:17] + "..."
            
            table.add_row(str(idx), name, account, region, ptype, live_status, perms)
        
        table.add_row("", "", "", "", "", "", "")
        table.add_row("[cyan]v[/cyan]", "[dim]View details[/dim]", "", "", "", "", "")
        table.add_row("[cyan]t[/cyan]", "[dim]Test all profiles[/dim]", "", "", "", "", "")
        table.add_row("[cyan]r[/cyan]", "[dim]Refresh SSO sessions[/dim]", "", "", "", "", "")
        table.add_row("0", "[dim]Back[/dim]", "", "", "", "", "")
        
        console.print(table)
        console.print()
        
        choice = Prompt.ask("Select action", default="0").strip().lower()
        
        if choice == "0":
            break
        elif choice == "v":
            # View details
            profile_choice = _interactive_profile_choice(profiles)
            if profile_choice:
                _display_profile_details(profile_choice)
                Prompt.ask("\n[dim]Press Enter to continue[/dim]", default="")
        elif choice == "t":
            # Test all profiles
            console.print()
            console.print("[bold]Testing all profiles...[/bold]")
            console.print()
            for profile in profiles:
                _test_profile_connectivity(profile)
            Prompt.ask("\n[dim]Press Enter to continue[/dim]", default="")
        elif choice == "r":
            # Refresh SSO sessions
            sso_profiles = [p for p in profiles if _profile_requires_sso(p)]
            if not sso_profiles:
                console.print("[yellow]No SSO profiles found[/yellow]")
                Prompt.ask("\n[dim]Press Enter to continue[/dim]", default="")
                continue
            
            console.print()
            console.print("[bold]SSO Profiles:[/bold]")
            for idx, profile in enumerate(sso_profiles, 1):
                console.print(f"  {idx}. {profile}")
            console.print()
            
            selected = Prompt.ask("Select profile to refresh (or 'all')", default="all").strip().lower()
            
            if selected == "all":
                for profile in sso_profiles:
                    try:
                        _run_sso_login(profile)
                    except Exception as e:
                        console.print(f"[red]Failed to refresh {profile}: {e}[/red]")
            else:
                try:
                    idx = int(selected) - 1
                    if 0 <= idx < len(sso_profiles):
                        _run_sso_login(sso_profiles[idx])
                except (ValueError, IndexError):
                    console.print("[red]Invalid selection[/red]")
            
            Prompt.ask("\n[dim]Press Enter to continue[/dim]", default="")
        elif choice.isdigit():
            idx = int(choice) - 1
            if 0 <= idx < len(profiles):
                selected = profiles[idx]
                _display_profile_details(selected)
                console.print()
                actions = ["Open Console", "Test Connectivity", "Refresh SSO (if applicable)", "Back"]
                action_table = Table(show_header=False, box=None)
                for i, action in enumerate(actions, 1):
                    action_table.add_row(f"[cyan]{i}.[/cyan]", action)
                console.print(action_table)
                console.print()
                
                action_choice = Prompt.ask("Select action", default="1")
                if action_choice == "1":
                    # Open console
                    try:
                        open_console(
                            selected,
                            DEFAULT_DURATION_SECONDS,
                            DEFAULT_ISSUER,
                            None,
                            False,
                            True,
                            None,
                            False,
                            True,
                            True,
                        )
                    except Exception as e:
                        console.print(f"[red]Error: {e}[/red]")
                elif action_choice == "2":
                    _test_profile_connectivity(selected)
                    Prompt.ask("\n[dim]Press Enter to continue[/dim]", default="")
                elif action_choice == "3":
                    if _profile_requires_sso(selected):
                        try:
                            _run_sso_login(selected)
                        except Exception as e:
                            console.print(f"[red]Error: {e}[/red]")
                    else:
                        console.print("[yellow]Profile does not use SSO[/yellow]")
                    Prompt.ask("\n[dim]Press Enter to continue[/dim]", default="")


def _build_profile_table(profiles: list[str], profile_data: dict[str, dict] | None = None) -> Table:
    """Build the profile selection table with current data."""
    table = Table(show_header=True, header_style="bold cyan")
    table.add_column("#", style="cyan", width=4)
    table.add_column("Profile", style="bold")
    table.add_column("Account", style="dim")
    table.add_column("Region", style="dim")
    table.add_column("Type", style="dim")
    table.add_column("Live", style="dim", width=6)
    table.add_column("Permissions", style="dim")
    
    profile_data = profile_data or {}
    
    for idx, name in enumerate(profiles, start=1):
        if name in profile_data:
            status = profile_data[name]
            account = str(status.get("account", "?"))
            region = str(status.get("region", "?"))
            is_sso = status.get("sso", False)
            ptype = "[yellow]SSO[/yellow]" if is_sso else "[green]IAM[/green]"
            
            # Live status
            if status.get("live", False):
                live_status = "[green]✓[/green]"
            elif status.get("credentials_available", False):
                live_status = "[yellow]⚠[/yellow]"
            else:
                live_status = "[red]✗[/red]"
            
            # Permissions
            perms = str(status.get("permissions", "?"))
            if len(perms) > 20:
                perms = perms[:17] + "..."
        else:
            # Still loading
            account = "[dim]...[/dim]"
            region = "[dim]...[/dim]"
            ptype = "[dim]...[/dim]"
            live_status = "[dim]...[/dim]"
            perms = "[dim]...[/dim]"
        
        table.add_row(
            str(idx),
            name,
            account,
            region,
            ptype,
            live_status,
            perms
        )
    
    # Add action rows
    table.add_row("0", "[dim]Cancel[/dim]", "", "", "", "", "")
    table.add_row("m", "[dim]Manage profiles...[/dim]", "", "", "", "", "")
    
    return table


def _interactive_profile_choice(profiles: Iterable[str], show_status: bool = True) -> str | None:
    """Enhanced interactive profile selection with account info."""
    if not sys.stdin.isatty():
        return None
    profiles = list(dict.fromkeys(profiles))
    if not profiles:
        return None
    
    console.print()
    console.print("[bold]Select an AWS profile:[/bold]")
    console.print()
    
    # Store profile data as we check them
    profile_data: dict[str, dict] = {}
    
    # Suppress botocore warnings during profile loading to keep output clean
    botocore_logger = logging.getLogger("botocore")
    original_level = botocore_logger.level
    botocore_logger.setLevel(logging.ERROR)  # Only show errors, not warnings
    
    try:
        # Show loading spinner and progressively update
        with Live(_build_profile_table(profiles, profile_data), console=console, refresh_per_second=10) as live:
            # Check each profile and update the table
            for name in profiles:
                # Get status with live check (this also suppresses warnings internally)
                status = _get_profile_status(name, check_live=True)
                profile_data[name] = status
                
                # Rebuild and update table
                live.update(_build_profile_table(profiles, profile_data))
    finally:
        # Restore original logging level
        botocore_logger.setLevel(original_level)
    
    # Table is already displayed, just show the prompt
    console.print()
    
    while True:
        choice = Prompt.ask("Enter choice", default="1").strip().lower()
        if choice == "0":
            return None
        if choice == "m":
            _interactive_profile_management()
            # Return to selection after management
            return _interactive_profile_choice(profiles, show_status)
        if choice.isdigit():
            idx = int(choice) - 1
            if 0 <= idx < len(profiles):
                selected = profiles[idx]
                console.print(f"[green]Selected:[/green] {selected}")
                return selected
        console.print("[red]Invalid selection, try again.[/red]")


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    """
    Parse command-line arguments.
    Supports both NetSPI's original arguments (for backwards compatibility) and our enhanced arguments.
    """
    parser = argparse.ArgumentParser(
        description=(
            "A tool to generate an AWS console sign-in link from API credentials "
            "using the federation endpoint. Enhanced with interactive features."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    
    # NetSPI-compatible argument groups (for backwards compatibility)
    profile_grp = parser.add_argument_group(title="Profile authentication")
    profile_grp.add_argument(
        "-p", "--profile",
        default=None,
        help="The profile to use for generating the link. Uses named profiles from the AWS CLI, "
             "as well as other Boto3 applications. Instructions available here: https://amzn.to/34ik2v7"
    )
    
    creds_grp = parser.add_argument_group(title="Credential authentication")
    creds_grp.add_argument(
        "-a", "--access-key-id",
        default=None,
        help="The AWS access key ID to use for authentication. Should start with 'AKIA' or 'ASIA', "
             "depending on the credential type in use (permanent/temporary)."
    )
    creds_grp.add_argument(
        "-s", "--secret-access-key",
        default=None,
        help="The AWS secret access key to use for authentication."
    )
    creds_grp.add_argument(
        "-t", "--session-token",
        default=None,
        help="The AWS session token to use for authentication. Generally required when using temporary credentials."
    )
    
    gen_grp = parser.add_argument_group(title="General arguments")
    gen_grp.add_argument(
        "-r", "--role-arn",
        default=None,
        help="The role to assume for console access, if needed."
    )
    gen_grp.add_argument(
        "-R", "--region",
        default=None,
        help="The AWS region you'd like the console link to refer to. If using -p, overrides the default region of the profile."
    )
    gen_grp.add_argument(
        "-o", "--open",
        action="store_true",
        help="Open the generated link in your system's default browser."
    )
    gen_grp.add_argument(
        "-v", "--verbose",
        action="count",
        default=0,
        help="Verbosity, repeat for more verbose output (up to 3). When used, disables Rich UI."
    )
    
    adv_grp = parser.add_argument_group(title="Advanced arguments")
    adv_grp.add_argument(
        "-eS", "--sts-endpoint",
        default=None,
        help="[advanced] The endpoint for connecting to STS, if connecting from behind a corporate proxy "
             "or an unknown partition. Expects a URL with a trailing slash. Overrides the URL based on -R."
    )
    adv_grp.add_argument(
        "-eF", "--federation-endpoint",
        default=None,
        help="[advanced] The endpoint for console federation, if connecting from behind a corporate proxy "
             "or an unknown partition. Expects a URL to send federation requests to."
    )
    adv_grp.add_argument(
        "-eC", "--console-endpoint",
        default=None,
        help="[advanced] The URL for console access, if connecting from behind a corporate proxy "
             "or an unknown partition. Expects a URL to forward the user to after obtaining their federation token."
    )
    
    # Enhanced arguments (our additions)
    enhanced_grp = parser.add_argument_group(title="Enhanced features")
    enhanced_grp.add_argument(
        "--stdout",
        action="store_true",
        help="Print the sign-in URL instead of opening a browser."
    )
    enhanced_grp.add_argument(
        "--no-browser",
        action="store_true",
        help="Do not attempt to open a browser window."
    )
    enhanced_grp.add_argument(
        "--copy",
        action="store_true",
        help="Copy the sign-in URL to your clipboard."
    )
    enhanced_grp.add_argument(
        "--duration",
        type=int,
        default=DEFAULT_DURATION_SECONDS,
        help=f"Session duration in seconds (default {DEFAULT_DURATION_SECONDS})."
    )
    enhanced_grp.add_argument(
        "--issuer",
        default=DEFAULT_ISSUER,
        help="Issuer URL to include in the federation request."
    )
    enhanced_grp.add_argument(
        "--destination",
        default=None,
        help="Destination URL for the console (defaults to the account landing page)."
    )
    enhanced_grp.add_argument(
        "--browser",
        default=None,
        help="Specific browser to use (passes through to Python's webbrowser module)."
    )
    enhanced_grp.add_argument(
        "--non-interactive",
        action="store_true",
        help="Disable all interactive prompts (profile selection, service selection, etc.)."
    )
    enhanced_grp.add_argument(
        "--list-profiles",
        action="store_true",
        help="List discovered AWS profiles and exit."
    )
    enhanced_grp.add_argument(
        "--no-auto-sso-login",
        action="store_true",
        help="Skip automatic `aws sso login` even if the profile uses SSO."
    )
    enhanced_grp.add_argument(
        "--manage",
        action="store_true",
        help="Open interactive profile management interface."
    )
    enhanced_grp.add_argument(
        "--profile-info",
        metavar="PROFILE",
        default=None,
        help="Show detailed information about a specific profile."
    )
    enhanced_grp.add_argument(
        "--test",
        metavar="PROFILE",
        default=None,
        nargs="?",
        const="",
        help="Test connectivity for a specific profile (or all if not specified)."
    )
    
    if argv:
        args = parser.parse_args(argv)
    else:
        args = parser.parse_args()
    
    return args


def main(argv: Sequence[str] | None = None) -> None:
    """
    Main entry point for aws_consoler CLI.
    Supports both NetSPI's original API (backwards compatibility) and enhanced interactive features.
    """
    # Set up logging
    logging.basicConfig(
        level=logging.WARNING,
        format=LOG_FORMAT
    )
    logger = logging.getLogger("aws_consoler.cli")
    
    # Parse arguments
    if argv:
        args = parse_args(argv)
    else:
        args = parse_args()
    
    # Set up verbosity
    use_rich_ui = True
    if args.verbose:
        cli_logger = logger
        logic_logger = logging.getLogger("aws_consoler.logic")
        if args.verbose == 1:
            cli_logger.setLevel(logging.INFO)
            logic_logger.setLevel(logging.INFO)
            use_rich_ui = False  # Disable Rich UI in verbose mode
        if args.verbose >= 2:
            cli_logger.setLevel(logging.DEBUG)
            logic_logger.setLevel(logging.DEBUG)
            use_rich_ui = False
        if args.verbose >= 3:
            logging.getLogger("boto3").setLevel(logging.DEBUG)
            logging.getLogger("botocore").setLevel(logging.DEBUG)
            logging.getLogger("urllib3").setLevel(logging.DEBUG)
            use_rich_ui = False
    
    # Validate arguments (NetSPI compatibility)
    if args.profile and (args.access_key_id or args.secret_access_key or args.session_token):
        logger.error("Profile cannot be combined with credential arguments.")
        sys.exit(2)
    
    if args.session_token and not (args.access_key_id and args.secret_access_key):
        logger.error("Session token must also have an access key ID/secret access key.")
        sys.exit(2)
    
    if bool(args.secret_access_key) != bool(args.access_key_id):
        logger.error("Access key ID and secret access key must be provided together.")
        sys.exit(2)
    
    # Enhanced features (our additions)
    if args.list_profiles:
        profiles = _list_profiles()
        for profile in profiles:
            if use_rich_ui and RICH_AVAILABLE:
                console.print(profile)
            else:
                print(profile)
        return
    
    if args.manage:
        if not use_rich_ui or not RICH_AVAILABLE:
            logger.error("Profile management requires Rich UI. Run without -v/--verbose.")
            sys.exit(1)
        _interactive_profile_management()
        return
    
    if args.profile_info:
        if not use_rich_ui or not RICH_AVAILABLE:
            logger.error("Profile info requires Rich UI. Run without -v/--verbose.")
            sys.exit(1)
        _display_profile_details(args.profile_info)
        return
    
    if args.test is not None:
        if args.test:
            _test_profile_connectivity(args.test)
        else:
            profiles = _list_profiles()
            if use_rich_ui and RICH_AVAILABLE:
                console.print("[bold]Testing all profiles...[/bold]")
                console.print()
            else:
                logger.info("Testing all profiles...")
            for profile in profiles:
                _test_profile_connectivity(profile)
        return
    
    # Determine if we're using NetSPI-style (direct creds/role) or enhanced mode
    using_netspi_style = bool(
        args.access_key_id or args.role_arn or 
        (args.profile and not args.non_interactive and not sys.stdin.isatty())
    )
    
    # If using NetSPI-style arguments, use logic.py directly
    if using_netspi_style or args.access_key_id or args.role_arn:
        try:
            logger.info("Using NetSPI-compatible mode.")
            url = logic.run(
                profile=args.profile,
                access_key_id=args.access_key_id,
                secret_access_key=args.secret_access_key,
                session_token=args.session_token,
                role_arn=args.role_arn,
                region=args.region,
                sts_endpoint=args.sts_endpoint,
                federation_endpoint=args.federation_endpoint,
                console_endpoint=args.console_endpoint,
                duration_seconds=args.duration,
                issuer=args.issuer,
                destination=args.destination,
            )
            
            # Handle output
            if args.stdout or args.no_browser:
                print(url)
            elif args.copy:
                _copy_to_clipboard(url)
                if use_rich_ui and RICH_AVAILABLE:
                    console.print("[green]✓[/green] Copied sign-in URL to clipboard.")
                else:
                    logger.info("Copied sign-in URL to clipboard.")
            elif args.open or (not args.no_browser and not args.stdout):
                webbrowser.open(url, new=2)
                if use_rich_ui and RICH_AVAILABLE:
                    console.print(f"[green]✓[/green] Opened AWS console")
                else:
                    logger.info("Opened AWS console in browser")
            else:
                print(url)
                
        except PermissionError as e:
            logger.critical(e)
            sys.exit(13)  # EACCES
        except HTTPError as e:
            logger.critical(e)
            sys.exit(13)  # EACCES
        except Exception as e:
            logger.critical(e)
            sys.exit(1)
        return
    
    # Enhanced interactive mode (our features)
    interactive = not args.non_interactive and use_rich_ui and RICH_AVAILABLE
    profile = _resolve_profile(args.profile, interactive=interactive)
    
    if not profile:
        if use_rich_ui and RICH_AVAILABLE:
            console.print("[red]Error:[/red] No profile selected or available.")
        else:
            logger.error("No profile selected or available.")
        sys.exit(1)
    
    if profile and profile != args.profile:
        if use_rich_ui and RICH_AVAILABLE:
            console.print(f"[dim]Using profile:[/dim] [bold]{profile}[/bold]")
        else:
            logger.info(f"Using profile: {profile}")

    try:
        open_console(
            profile,
            duration_seconds=args.duration,
            issuer=args.issuer,
            destination=args.destination,
            echo_to_stdout=args.stdout,
            open_browser=(args.open or (not args.no_browser and not args.stdout)),
            browser=args.browser,
            copy_to_clipboard=args.copy,
            auto_sso_login=not args.no_auto_sso_login,
            interactive=interactive,
        )
    except RuntimeError as exc:
        if use_rich_ui and RICH_AVAILABLE:
            # Parse Rich markup in error messages if present
            error_msg = str(exc)
            console.print()
            console.print(f"[red]✗ Error:[/red]")
            console.print()
            # Split on newlines to preserve formatting
            for line in error_msg.split('\n'):
                console.print(f"  {line}")
            console.print()
        else:
            logger.critical(exc)
        sys.exit(1)
    except KeyboardInterrupt:
        if use_rich_ui and RICH_AVAILABLE:
            console.print("\n[yellow]Cancelled.[/yellow]")
        else:
            logger.info("Cancelled by user")
        sys.exit(130)


def _resolve_profile(
    profile_arg: str | None,
    *,
    interactive: bool,
) -> str | None:
    if profile_arg:
        return profile_arg
    env_profile = os.environ.get("AWS_PROFILE")
    if env_profile:
        return env_profile
    profiles = _list_profiles()
    if not profiles:
        return None
    if len(profiles) == 1:
        return profiles[0]
    if interactive:
        selection = _interactive_profile_choice(profiles)
        if selection:
            return selection
    return None


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]) or 0)
