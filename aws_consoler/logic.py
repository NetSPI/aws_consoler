# -*- coding: utf-8 -*-
"""
Main logic module for aws_consoler.
Enhanced version with interactive features while maintaining backwards compatibility.
"""

from __future__ import annotations

import json
import logging
import re
import urllib.parse
from typing import Optional
from urllib import error as urlerror, parse, request

import boto3
from botocore.exceptions import ClientError, BotoCoreError, NoCredentialsError

logger = logging.getLogger(__name__)


def get_partition_endpoints(region: Optional[str] = None) -> dict[str, str]:
    """
    Get partition-specific endpoints based on region.
    
    :param region: AWS region name
    :return: Dictionary with partition, console, and federation endpoints
    """
    if not region:
        region = "us-east-1"  # Default to standard AWS
    
    # AWS China endpoints
    if re.match(r"^cn-\w+-\d+$", region):
        logger.info("Using AWS China partition.")
        return {
            "partition": "aws-cn",
            "console": "https://console.amazonaws.cn/console/home",
            "federation": "https://signin.amazonaws.cn/federation",
        }

    # AWS GovCloud endpoints
    if re.match(r"^us-gov-\w+-\d+$", region):
        logger.info("Using AWS GovCloud partition.")
        return {
            "partition": "aws-us-gov",
            "console": "https://console.amazonaws-us-gov.com/console/home",
            "federation": "https://signin.amazonaws-us-gov.com/federation"
        }

    # AWS ISO endpoints
    if re.match(r"^us-iso-\w+-\d+$", region):
        logger.warning("Using undocumented AWS ISO partition, guessing URLs!")
        return {
            "partition": "aws-iso",
            "console": "https://console.c2s.ic.gov/console/home",
            "federation": "https://signin.c2s.ic.gov/federation"
        }

    # AWS ISOB endpoints
    if re.match(r"^us-isob-\w+-\d+$", region):
        logger.warning("Using undocumented AWS ISOB partition, guessing URLs!")
        return {
            "partition": "aws-iso-b",
            "console": "https://console.sc2s.sgov.gov/console/home",
            "federation": "https://signin.sc2s.sgov.gov/federation"
        }

    # Standard AWS partition
    if re.match(r"^(us|eu|ap|sa|ca|me)-\w+-\d+$", region):
        pass
    else:
        logger.warning("Could not detect partition! Using AWS Standard. "
                       "If this is incorrect, consider using custom endpoints.")
    
    return {
        "partition": "aws",
        "console": "https://console.aws.amazon.com/console/home",
        "federation": "https://signin.aws.amazon.com/federation"
    }


def create_session(
    profile: Optional[str] = None,
    access_key_id: Optional[str] = None,
    secret_access_key: Optional[str] = None,
    session_token: Optional[str] = None,
    region: Optional[str] = None,
    sts_endpoint: Optional[str] = None,
) -> boto3.Session:
    """
    Create a boto3 session from various credential sources.
    
    :param profile: AWS profile name
    :param access_key_id: Direct access key ID
    :param secret_access_key: Direct secret access key
    :param session_token: Direct session token
    :param region: AWS region
    :param sts_endpoint: Custom STS endpoint URL
    :return: boto3.Session
    """
    if profile:
        logger.debug("Using CLI-provided profile.")
        session = boto3.Session(profile_name=profile, region_name=region)
        logger.info('Profile session using "%s" established.', profile)
    elif access_key_id:
        logger.debug("Using CLI-provided credentials.")
        session = boto3.Session(
            aws_access_key_id=access_key_id,
            aws_secret_access_key=secret_access_key,
            aws_session_token=session_token,
            region_name=region
        )
        logger.info("Session using credential variables established.")
    else:
        logger.debug("No credentials detected, forwarding to Boto3.")
        session = boto3.Session(region_name=region)
        logger.info("Boto3 session established.")
    
    return session


def assume_role_or_federate(
    session: boto3.Session,
    role_arn: Optional[str] = None,
    sts_endpoint: Optional[str] = None,
) -> boto3.Session:
    """
    Assume a role or create a federation token for permanent credentials.
    
    :param session: Current boto3 session
    :param role_arn: Role ARN to assume (optional)
    :param sts_endpoint: Custom STS endpoint URL
    :return: New session with temporary credentials
    """
    sts = session.client("sts", endpoint_url=sts_endpoint)
    
    # If we have a role ARN, assume it
    if role_arn:
        logger.debug("Role detected, setting up STS.")
        logger.info('Assuming role "%s" via STS.', role_arn)
        try:
            resp = sts.assume_role(
                RoleArn=role_arn,
                RoleSessionName="aws_consoler"
            )
            creds = resp["Credentials"]
            logger.debug("Role assumed, setting up session.")
            session = boto3.Session(
                aws_access_key_id=creds["AccessKeyId"],
                aws_secret_access_key=creds["SecretAccessKey"],
                aws_session_token=creds["SessionToken"]
            )
            logger.info("New role session established.")
            return session
        except ClientError as e:
            raise PermissionError(
                f"Error assuming role: {e}. Ensure the role ARN is correct "
                f"and you have permission to assume it."
            )
    
    # If we are still a permanent IAM credential, use sts:GetFederationToken
    try:
        creds = session.get_credentials()
        if creds:
            frozen = creds.get_frozen_credentials()
            if frozen.access_key.startswith("AKIA"):
                logger.warning("Creds still permanent, creating federated session.")
                try:
                    resp = sts.get_federation_token(
                        Name="aws_consoler",
                        PolicyArns=[
                            {"arn": "arn:aws:iam::aws:policy/AdministratorAccess"}
                        ]
                    )
                    logger.debug("Federation session created, setting up session.")
                    fed_creds = resp["Credentials"]
                    session = boto3.Session(
                        aws_access_key_id=fed_creds["AccessKeyId"],
                        aws_secret_access_key=fed_creds["SecretAccessKey"],
                        aws_session_token=fed_creds["SessionToken"]
                    )
                    logger.info("New federated session established.")
                    return session
                except ClientError as e:
                    message = (
                        "Error obtaining federation token from STS. Ensure "
                        "the IAM user has sts:GetFederationToken permissions, "
                        "or provide a role to assume."
                    )
                    raise PermissionError(message) from e
    except (BotoCoreError, NoCredentialsError, AttributeError):
        # If we can't check or it's already temporary, just continue
        pass
    
    return session


def get_federation_token(
    credentials: dict[str, str],
    duration_seconds: int = 43200,
    federation_endpoint: Optional[str] = None,
    region: Optional[str] = None,
) -> str:
    """
    Get a federation sign-in token from AWS.
    
    :param credentials: Dictionary with sessionId, sessionKey, sessionToken
    :param duration_seconds: Duration for the federation token
    :param federation_endpoint: Custom federation endpoint (optional)
    :param region: AWS region for partition detection
    :return: Sign-in token string
    """
    if not federation_endpoint:
        partition_metadata = get_partition_endpoints(region)
        federation_endpoint = partition_metadata["federation"]
    
    json_creds = json.dumps(credentials)
    params = {
        "Action": "getSigninToken",
        "SessionDuration": duration_seconds,
        "Session": json_creds
    }
    
    logger.debug("Creating console federation token.")
    query = "?" + urllib.parse.urlencode(params)
    request_url = federation_endpoint + query
    
    try:
        with request.urlopen(request_url) as response:
            if response.status != 200:
                raise RuntimeError("Failed to retrieve federation token")
            result = json.loads(response.read())
            return result["SigninToken"]
    except urlerror.URLError as exc:
        raise RuntimeError(
            f"Failed to reach AWS federation endpoint: {exc}"
        ) from exc


def build_console_url(
    signin_token: str,
    region: Optional[str] = None,
    destination: Optional[str] = None,
    console_endpoint: Optional[str] = None,
    federation_endpoint: Optional[str] = None,
    issuer: str = "consoler.local",
) -> str:
    """
    Build the final AWS console sign-in URL.
    
    :param signin_token: Federation sign-in token
    :param region: AWS region to open console in
    :param destination: Custom destination URL (optional)
    :param console_endpoint: Custom console endpoint (optional)
    :param federation_endpoint: Custom federation endpoint (optional)
    :param issuer: Issuer identifier
    :return: Complete sign-in URL
    """
    if not federation_endpoint:
        partition_metadata = get_partition_endpoints(region)
        federation_endpoint = partition_metadata["federation"]
    
    if not console_endpoint:
        partition_metadata = get_partition_endpoints(region)
        console_endpoint = partition_metadata["console"]
    
    # Build destination URL
    if destination:
        dest_url = destination
    else:
        console_params = {}
        if region:
            console_params["region"] = region
        if console_params:
            dest_url = console_endpoint + "?" + urllib.parse.urlencode(console_params)
        else:
            dest_url = console_endpoint
    
    login_params = {
        "Action": "login",
        "Issuer": issuer,
        "Destination": dest_url,
        "SigninToken": signin_token
    }
    
    login_url = federation_endpoint + "?" + urllib.parse.urlencode(login_params)
    logger.info("URL generated!")
    return login_url


def run(
    profile: Optional[str] = None,
    access_key_id: Optional[str] = None,
    secret_access_key: Optional[str] = None,
    session_token: Optional[str] = None,
    role_arn: Optional[str] = None,
    region: Optional[str] = None,
    sts_endpoint: Optional[str] = None,
    federation_endpoint: Optional[str] = None,
    console_endpoint: Optional[str] = None,
    duration_seconds: int = 43200,
    issuer: str = "consoler.local",
    destination: Optional[str] = None,
) -> str:
    """
    Main function to generate AWS console sign-in URL.
    Compatible with NetSPI's original API.
    
    :param profile: AWS profile name
    :param access_key_id: Direct access key ID
    :param secret_access_key: Direct secret access key
    :param session_token: Direct session token
    :param role_arn: Role ARN to assume
    :param region: AWS region
    :param sts_endpoint: Custom STS endpoint
    :param federation_endpoint: Custom federation endpoint
    :param console_endpoint: Custom console endpoint
    :param duration_seconds: Session duration in seconds
    :param issuer: Issuer identifier
    :param destination: Custom destination URL
    :return: Sign-in URL string
    """
    # Create initial session
    session = create_session(
        profile=profile,
        access_key_id=access_key_id,
        secret_access_key=secret_access_key,
        session_token=session_token,
        region=region,
        sts_endpoint=sts_endpoint,
    )
    
    # Assume role or federate if needed
    session = assume_role_or_federate(
        session,
        role_arn=role_arn,
        sts_endpoint=sts_endpoint,
    )
    
    # Verify credentials are valid
    sts = session.client("sts", endpoint_url=sts_endpoint)
    resp = sts.get_caller_identity()
    logger.info("Session valid, attempting to federate as %s.", resp["Arn"])
    
    # Get credentials
    creds = session.get_credentials().get_frozen_credentials()
    logger.debug("Session credentials frozen.")
    
    credentials_dict = {
        "sessionId": creds.access_key,
        "sessionKey": creds.secret_key,
        "sessionToken": creds.token,
    }
    
    # Get federation token
    fed_token = get_federation_token(
        credentials_dict,
        duration_seconds=duration_seconds,
        federation_endpoint=federation_endpoint,
        region=region or session.region_name,
    )
    
    # Build console URL
    login_url = build_console_url(
        fed_token,
        region=region or session.region_name,
        destination=destination,
        console_endpoint=console_endpoint,
        federation_endpoint=federation_endpoint,
        issuer=issuer,
    )
    
    return login_url


