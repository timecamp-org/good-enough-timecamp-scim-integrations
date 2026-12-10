import os
from typing import Any, Dict, Iterable, List, Optional, Set
from dotenv import load_dotenv
from dataclasses import dataclass, field

@dataclass
class TimeCampConfig:
    """Configuration for TimeCamp integration."""
    api_key: Optional[str]
    domain: str
    root_group_id: Optional[int]
    ignored_user_ids: Set[int]
    show_external_id: bool
    skip_departments: str
    use_supervisor_groups: bool
    use_department_groups: bool
    disable_new_users: bool
    disable_external_id_sync: bool
    disable_additional_email_sync: bool
    disable_custom_fields_sync: bool
    update_email_on_external_id: bool
    disable_manual_user_updates: bool
    disable_user_deactivation: bool
    disable_group_updates: bool
    disable_role_updates: bool
    disable_groups_creation: bool
    use_job_title_name_users: bool
    use_job_title_name_groups: bool
    replace_email_domain: str
    use_is_supervisor_role: bool
    disabled_users_group_id: int
    exclude_regex: str
    change_groups_regex: str
    prepare_transform_config: str
    remove_empty_groups: bool
    ssl_verify: bool
    persistent_settings: bool
    # Groups made by hand in TimeCamp that the source does not have. Path matching sees through them.
    manual_group_ids: Set[int] = field(default_factory=set)
    # Groups whose users sync keeps in place. It only adds users and disables missing ones there.
    frozen_group_ids: Set[int] = field(default_factory=set)

    @classmethod
    def from_env(cls, validate_auth: bool = True) -> 'TimeCampConfig':
        """
        Create configuration from environment variables.
        
        Args:
            validate_auth: If True, validate presence of API key and root group ID.
        """
        load_dotenv()
        
        api_key = os.getenv('TIMECAMP_API_KEY')
        if validate_auth and not api_key:
            raise ValueError("Missing TIMECAMP_API_KEY environment variable")
            
        root_group_id = os.getenv('TIMECAMP_ROOT_GROUP_ID')
        if validate_auth and not root_group_id:
            raise ValueError("Missing TIMECAMP_ROOT_GROUP_ID environment variable")
            
        # Parse other environment variables
        domain = os.getenv('TIMECAMP_DOMAIN', 'app.timecamp.com')
        ignored_user_ids_str = os.getenv('TIMECAMP_IGNORED_USER_IDS', '')
        show_external_id = os.getenv('TIMECAMP_SHOW_EXTERNAL_ID', 'false').lower() == 'true'
        skip_departments = os.getenv('TIMECAMP_SKIP_DEPARTMENTS', '').strip()
        use_supervisor_groups = os.getenv('TIMECAMP_USE_SUPERVISOR_GROUPS', 'false').lower() == 'true'
        use_department_groups = os.getenv('TIMECAMP_USE_DEPARTMENT_GROUPS', 'true').lower() == 'true'
        disable_new_users = os.getenv('TIMECAMP_DISABLE_NEW_USERS', 'false').lower() == 'true'
        disable_external_id_sync = os.getenv('TIMECAMP_DISABLE_EXTERNAL_ID_SYNC', 'false').lower() == 'true'
        disable_additional_email_sync = os.getenv('TIMECAMP_DISABLE_ADDITIONAL_EMAIL_SYNC', 'false').lower() == 'true'
        disable_custom_fields_sync = os.getenv('TIMECAMP_DISABLE_CUSTOM_FIELDS_SYNC', 'false').lower() == 'true'
        update_email_on_external_id = os.getenv('TIMECAMP_UPDATE_EMAIL_ON_EXTERNAL_ID', 'false').lower() == 'true'
        disable_manual_user_updates = os.getenv('TIMECAMP_DISABLE_MANUAL_USER_UPDATES', 'false').lower() == 'true'
        disable_user_deactivation = os.getenv('TIMECAMP_DISABLE_USER_DEACTIVATION', 'false').lower() == 'true'
        disable_group_updates = os.getenv('TIMECAMP_DISABLE_GROUP_UPDATES', 'false').lower() == 'true'
        disable_role_updates = os.getenv('TIMECAMP_DISABLE_ROLE_UPDATES', 'false').lower() == 'true'
        disable_groups_creation = os.getenv('TIMECAMP_DISABLE_GROUPS_CREATION', 'false').lower() == 'true'
        use_job_title_name_users = os.getenv('TIMECAMP_USE_JOB_TITLE_NAME_USERS', 'false').lower() == 'true'
        use_job_title_name_groups = os.getenv('TIMECAMP_USE_JOB_TITLE_NAME_GROUPS', 'false').lower() == 'true'
        replace_email_domain = os.getenv('TIMECAMP_REPLACE_EMAIL_DOMAIN', '').strip()
        use_is_supervisor_role = os.getenv('TIMECAMP_USE_IS_SUPERVISOR_ROLE', 'false').lower() == 'true'
        disabled_users_group_id = int(os.getenv('TIMECAMP_DISABLED_USERS_GROUP_ID', '0'))
        exclude_regex = os.getenv('TIMECAMP_EXCLUDE_REGEX', '').strip()
        change_groups_regex = os.getenv('TIMECAMP_CHANGE_GROUPS_REGEX', '').strip()
        prepare_transform_config = os.getenv('TIMECAMP_PREPARE_TRANSFORM_CONFIG', '').strip()
        remove_empty_groups = os.getenv('TIMECAMP_REMOVE_EMPTY_GROUPS', 'false').lower() == 'true'
        ssl_verify = os.getenv('TIMECAMP_SSL_VERIFY', 'false').lower() == 'true'
        persistent_settings = os.getenv('TIMECAMP_SYNC_PERSISTENT_SETTINGS', 'false').lower() == 'true'
        manual_group_ids = parse_id_list(
            os.getenv('TIMECAMP_MANUAL_GROUP_IDS', ''), 'TIMECAMP_MANUAL_GROUP_IDS'
        )
        frozen_group_ids = parse_id_list(
            os.getenv('TIMECAMP_FROZEN_GROUP_IDS', ''), 'TIMECAMP_FROZEN_GROUP_IDS'
        )
        
        # Parse ignored user IDs
        ignored_user_ids = {
            int(uid.strip()) 
            for uid in ignored_user_ids_str.split(',') 
            if uid.strip()
        }

        root_group_id_int = int(root_group_id) if root_group_id else 0
        if root_group_id_int in manual_group_ids or root_group_id_int in frozen_group_ids:
            raise ValueError(
                "TIMECAMP_MANUAL_GROUP_IDS and TIMECAMP_FROZEN_GROUP_IDS cannot contain TIMECAMP_ROOT_GROUP_ID"
            )
        
        return cls(
            api_key=api_key,
            domain=domain,
            root_group_id=int(root_group_id) if root_group_id else 0,
            ignored_user_ids=ignored_user_ids,
            show_external_id=show_external_id,
            skip_departments=skip_departments,
            use_supervisor_groups=use_supervisor_groups,
            use_department_groups=use_department_groups,
            disable_new_users=disable_new_users,
            disable_external_id_sync=disable_external_id_sync,
            disable_additional_email_sync=disable_additional_email_sync,
            disable_custom_fields_sync=disable_custom_fields_sync,
            update_email_on_external_id=update_email_on_external_id,
            disable_manual_user_updates=disable_manual_user_updates,
            disable_user_deactivation=disable_user_deactivation,
            disable_group_updates=disable_group_updates,
            disable_role_updates=disable_role_updates,
            disable_groups_creation=disable_groups_creation,
            use_job_title_name_users=use_job_title_name_users,
            use_job_title_name_groups=use_job_title_name_groups,
            replace_email_domain=replace_email_domain,
            use_is_supervisor_role=use_is_supervisor_role,
            disabled_users_group_id=disabled_users_group_id,
            exclude_regex=exclude_regex,
            change_groups_regex=change_groups_regex,
            prepare_transform_config=prepare_transform_config,
            remove_empty_groups=remove_empty_groups,
            ssl_verify=ssl_verify,
            persistent_settings=persistent_settings,
            manual_group_ids=manual_group_ids,
            frozen_group_ids=frozen_group_ids,
        )

def parse_id_list(value: Optional[str], variable_name: str = "value") -> Set[int]:
    """Parse a comma-separated list of integer ids."""
    ids = set()
    for part in (value or "").split(","):
        part = part.strip()
        if not part:
            continue
        try:
            ids.add(int(part))
        except ValueError:
            raise ValueError(
                f"{variable_name} must be a comma-separated list of group IDs, got '{part}'"
            ) from None
    return ids

def collect_subtree_group_ids(groups: List[Dict[str, Any]], root_ids: Iterable[Any]) -> Set[str]:
    """Return the given group ids and every descendant group id, as strings."""
    children: Dict[str, List[str]] = {}
    for group in groups:
        parent_id = str(group.get('parent_id', '0'))
        children.setdefault(parent_id, []).append(str(group['group_id']))

    found: Set[str] = set()
    queue = [str(group_id) for group_id in root_ids]
    while queue:
        group_id = queue.pop()
        if group_id in found:
            continue
        found.add(group_id)
        queue.extend(children.get(group_id, []))
    return found

def obfuscate_secret(value):
    """Obfuscate a secret value, showing only first and last 2 characters."""
    if not value:
        return "(not set)"
    value = str(value)
    if len(value) <= 4:
        return "****"
    return value[:2] + "*" * (len(value) - 4) + value[-2:]

def clean_name(name: Optional[str]) -> str: # bug in TimeCamp API - it doesn't accept some special characters
    """Clean special characters from name."""
    if not name:
        return ""
        
    # Replace or remove special characters
    replacements = {
        "(": "",
        ")": "",
        "{": "",
        "}": "",
        "`": "",
        "´": "",
        """: "",
        """: "",
        "_": "",
    }
    result = str(name)
    for char, replacement in replacements.items():
        result = result.replace(char, replacement)
    return result.strip()

def get_users_file() -> str:
    """Get the users JSON file path and verify it exists."""
    from .storage import file_exists
    
    filename = "var/users.json"
    if not file_exists(filename):
        raise FileNotFoundError("var/users.json file not found. Please run the integration script first.")
    return filename

def clean_department_path(path: Optional[str], config: Optional[TimeCampConfig] = None) -> str:
    """Clean and normalize department path. If config is provided with skip_departments, remove those prefixes."""
    if not path:
        return ""
        
    normalized_path = '/'.join(part.strip() for part in path.split('/') if part.strip())
    
    # Skip departments if config is provided and skip_departments is set
    if config and config.skip_departments and config.skip_departments.strip():
        skip_departments_str = config.skip_departments.strip()
        
        # Parse comma-separated list of prefixes to skip
        skip_prefixes = [prefix.strip() for prefix in skip_departments_str.split(',') if prefix.strip()]
        
        # Try each skip prefix until we find a match
        for skip_prefix in skip_prefixes:
            # Check if the normalized path exactly matches the skip_departments
            if normalized_path == skip_prefix:
                return ""
                
            # Check if it's a prefix, but only if it's a full component match
            # For example: if skip is "foo" and path is "foo/bar", it will match
            # but if skip is "fo" and path is "foo/bar", it won't match
            parts = normalized_path.split('/')
            skip_parts = skip_prefix.split('/')
            
            # Only match if all skip parts match exactly the beginning of the path
            if (len(parts) >= len(skip_parts) and 
                all(parts[i] == skip_parts[i] for i in range(len(skip_parts)))):
                return '/'.join(parts[len(skip_parts):])
            
    return normalized_path 