"""Compatibility imports for existing token tools."""
from .cn.garth_auth import (
    GARTH_BROWSER_USER_AGENT, GarthOAuthConsumerError, apply_browser_user_agent,
    configure_domain, load_garth, remove_garth_user_agent,
)
