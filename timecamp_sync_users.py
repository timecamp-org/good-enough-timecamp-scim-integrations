#!/usr/bin/env python3
"""
Stage 2: TimeCamp Synchronization (Version 2)
This script reads the prepared var/timecamp_users.json and synchronizes
users and groups with TimeCamp API.
"""

import os
import json
import time
import argparse
from typing import Any, Callable, Dict, Iterable, List, NamedTuple, Optional, Set, Tuple
import requests
from dotenv import load_dotenv
from common.custom_fields import custom_field_values_equal, is_valid_number
from common.logger import setup_logger
from common.utils import TimeCampConfig, collect_subtree_group_ids, obfuscate_secret
from common.api import TimeCampAPI
from common.storage import load_json_file, save_json_file, file_exists

PENDING_SETTINGS_FILE = 'var/pending_user_settings.json'
PENDING_NEW_USERS_FILE = 'var/pending_new_users.json'

# Load environment variables
load_dotenv()

# Initialize logger
logger = setup_logger('timecamp_sync_v2')


def obfuscate_secret(value):
    """Obfuscate a secret value, showing only first and last 2 characters."""
    if not value:
        return "(not set)"
    value = str(value)
    if len(value) <= 4:
        return "****"
    return value[:2] + "*" * (len(value) - 4) + value[-2:]


class GroupView(NamedTuple):
    """TimeCamp groups as the source paths see them."""

    # Groups that path matching uses. Each has 'visible_parent_id', the parent the source path uses.
    visible: List[Dict[str, Any]]
    # Group outside a manual group that repeats a group inside it -> ID of the group inside
    copy_of: Dict[str, str]


def format_ids(ids: Iterable[int]) -> str:
    """Comma-separated sorted IDs for logs, or '(not set)'."""
    return ', '.join(str(group_id) for group_id in sorted(ids)) or '(not set)'


def group_depth(group_id: str, groups_by_id: Dict[str, Dict[str, Any]]) -> int:
    """Number of known ancestors of a group, including itself. Safe for broken parent loops."""
    depth = 0
    seen: Set[str] = set()
    while group_id in groups_by_id and group_id not in seen:
        seen.add(group_id)
        group_id = str(groups_by_id[group_id].get('parent_id', '0'))
        depth += 1
    return depth


class TimeCampSynchronizer:
    """Handles synchronization of users and groups with TimeCamp."""
    
    def __init__(self, api: TimeCampAPI, config: TimeCampConfig):
        self.api = api
        self.config = config
        self.newly_created_users = []
        self.pending_settings = {}
        # User custom field templates by exact and case-insensitive name, loaded on first use
        self.custom_field_templates: Optional[Dict[str, Dict[str, Any]]] = None
        self.custom_field_templates_casefold: Dict[str, Optional[Dict[str, Any]]] = {}
        # Current custom field values: {user_id: {template_id: value}}; None until loaded
        self.custom_field_values: Optional[Dict[int, Dict[int, Optional[str]]]] = None
        self.custom_fields_unavailable = False
        self.reported_custom_field_problems: Set[str] = set()
        self.frozen_subtree_ids: Set[str] = set()

    def _group_view(self, groups: List[Dict[str, Any]]) -> GroupView:
        """Return the groups as the source paths see them.

        Manual groups are transparent: each child hangs under the nearest
        non-manual ancestor, so the source path Region/Team_A matches Team_A in
        Region/Manual_Group/Team_A. When the same name is at the same place
        inside and outside a manual group, the group inside wins. The group
        outside is a copy: path matching ignores it and its subgroups.
        Other groups with the same name at the same place work as before:
        the last one wins.
        """
        manual_ids = {str(group_id) for group_id in self.config.manual_group_ids}
        by_id = {str(group['group_id']): group for group in groups}

        def visible_parent_id(group: Dict[str, Any]) -> str:
            parent_id = str(group.get('parent_id', '0'))
            while parent_id in manual_ids and parent_id in by_id:
                parent_id = str(by_id[parent_id].get('parent_id', '0'))
            return parent_id

        same_place: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
        for group in groups:
            if str(group['group_id']) in manual_ids:
                continue
            parent_id = visible_parent_id(group)
            entry = {
                'group_id': group['group_id'],
                'name': group['name'].strip(),
                'parent_id': group.get('parent_id'),
                'visible_parent_id': parent_id,
                'in_manual_group': parent_id != str(group.get('parent_id', '0')),
            }
            same_place.setdefault((parent_id, entry['name']), []).append(entry)

        winners: List[Dict[str, Any]] = []
        copy_of: Dict[str, str] = {}
        for entries in same_place.values():
            inside = [entry for entry in entries if entry['in_manual_group']]
            winner = (inside or entries)[-1]
            winners.append(winner)
            if inside:
                for entry in entries:
                    if not entry['in_manual_group']:
                        copy_of[str(entry['group_id'])] = str(winner['group_id'])

        winner_ids = {str(entry['group_id']) for entry in winners}
        losers = set(by_id) - manual_ids - winner_ids
        hidden = collect_subtree_group_ids(groups, losers) - manual_ids
        visible = [entry for entry in winners if str(entry['group_id']) not in hidden]
        return GroupView(visible=visible, copy_of=copy_of)

    def _build_group_paths(self, groups: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
        """Build a map of full paths to group details from flat group list."""
        return self._paths_for_visible_groups(self._group_view(groups).visible)

    def _log_group_config_problems(self, groups: List[Dict[str, Any]], view: GroupView) -> None:
        """Warn about configured group IDs that do not exist and about copies of manual subgroups."""
        groups_by_id = {str(group['group_id']): group for group in groups}
        for variable, group_ids in (
            ('TIMECAMP_MANUAL_GROUP_IDS', self.config.manual_group_ids),
            ('TIMECAMP_FROZEN_GROUP_IDS', self.config.frozen_group_ids),
        ):
            unknown = sorted(str(group_id) for group_id in group_ids if str(group_id) not in groups_by_id)
            if unknown:
                logger.warning(f"{variable} has group IDs that are not in TimeCamp: {', '.join(unknown)}")

        for copy_id, inside_id in view.copy_of.items():
            logger.warning(
                f"Group '{groups_by_id[copy_id]['name'].strip()}' (ID: {copy_id}) repeats group ID {inside_id} "
                f"inside a manual group. Sync uses ID {inside_id} and ignores ID {copy_id} and its subgroups"
            )

    def _paths_for_visible_groups(self, visible: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
        """Build source paths from GroupView.visible groups."""
        groups_by_id = {str(group['group_id']): group for group in visible}
        path_map = {}
        
        for group in visible:
            path_parts = []
            current = group
            
            # Follow the visible parent chain so manual groups stay transparent
            while current:
                path_parts.insert(0, current['name'])
                current = groups_by_id.get(str(current.get('visible_parent_id')))
                
            full_path = '/'.join(path_parts)
            path_map[full_path] = {
                'group_id': group['group_id'],
                'name': group['name'],
                'parent_id': group.get('parent_id')
            }
            
        return path_map
    
    def _get_required_groups(self, timecamp_users: List[Dict[str, Any]]) -> Set[str]:
        """Extract all unique group paths from TimeCamp users, but only for active users."""
        group_paths = set()
        
        for user in timecamp_users:
            # Only consider active users when determining required groups
            if user.get('timecamp_status') != 'active':
                continue
                
            breadcrumb = user.get('timecamp_groups_breadcrumb', '')
            if breadcrumb:
                # Add the full path
                group_paths.add(breadcrumb)
                
                # Also add all parent paths
                parts = breadcrumb.split('/')
                for i in range(1, len(parts)):
                    parent_path = '/'.join(parts[:i])
                    group_paths.add(parent_path)
                    
        return group_paths
    
    def _sync_groups(self, required_groups: Set[str], dry_run: bool = False) -> Dict[str, Dict[str, Any]]:
        """Synchronize required group structure with TimeCamp."""
        # Get current groups
        current_groups = self.api.get_groups()
        self.frozen_subtree_ids = collect_subtree_group_ids(
            current_groups, self.config.frozen_group_ids
        )
        view = self._group_view(current_groups)
        self._log_group_config_problems(current_groups, view)
        current_paths = self._paths_for_visible_groups(view.visible)
        
        logger.debug(f"Current group paths in TimeCamp: {list(current_paths.keys())}")
        logger.debug(f"Required group paths: {required_groups}")
        
        # Organize visible groups by the parent the source path uses.
        # Children of a manual group are stored under its non-manual ancestor.
        groups_by_parent = {}
        for group in view.visible:
            groups_by_parent.setdefault(group['visible_parent_id'], {})[group['name']] = group
        
        # Process each required path
        for full_path in sorted(required_groups, key=lambda x: len(x.split('/'))):
            if not full_path or full_path in current_paths:
                continue
                
            # Create the path hierarchy
            parts = [p.strip() for p in full_path.split('/') if p.strip()]
            current_path = ''
            parent_id = str(self.config.root_group_id)
            
            for i, part in enumerate(parts):
                current_path = f"{current_path}/{part}" if current_path else part
                
                # Check if this part already exists under the current parent
                existing_group = groups_by_parent.get(parent_id, {}).get(part)
                
                if existing_group:
                    parent_id = str(existing_group['group_id'])
                    current_paths[current_path] = {
                        'group_id': existing_group['group_id'],
                        'name': part,
                        'parent_id': existing_group.get('parent_id')
                    }
                else:
                    # Create new group
                    if not dry_run and not self.config.disable_groups_creation:
                        logger.info(f"Creating group: {part} under parent {parent_id}")
                        group_id = self.api.add_group(part, int(parent_id))
                        
                        # Update tracking structures
                        current_paths[current_path] = {
                            'group_id': group_id,
                            'name': part,
                            'parent_id': parent_id
                        }
                        groups_by_parent.setdefault(parent_id, {})[part] = {
                            'group_id': group_id,
                            'name': part,
                            'parent_id': parent_id
                        }
                        parent_id = str(group_id)
                    elif self.config.disable_groups_creation:
                        logger.info(f"Skipping group creation: {part} under parent {parent_id} (disable_groups_creation is enabled)")
                        parent_id = '-1'  # Dummy ID when group creation is disabled
                    else:
                        logger.info(f"[DRY RUN] Would create group: {part} under parent {parent_id}")
                        parent_id = '-1'  # Dummy ID for dry run
                        
        return current_paths
    
    def _sync_users(self, timecamp_users: List[Dict[str, Any]], 
                   group_structure: Dict[str, Dict[str, Any]], 
                   dry_run: bool = False) -> None:
        """Synchronize users with TimeCamp."""
        # Get current TimeCamp users
        current_tc_users = self.api.get_users(include_enabled=False)
        tc_users_by_email = {user['email'].lower(): user for user in current_tc_users}
        
        # Get additional user data
        all_user_ids = [int(user['user_id']) for user in current_tc_users]
        additional_emails = {}
        external_ids = {}
        manually_added = {}
        current_roles = {}
        
        if all_user_ids:
            settings = self.api.get_user_settings_bulk(
                all_user_ids,
                ['additional_email', 'external_id', 'added_manually', 'disabled_user']
            )
            additional_emails = settings.get('additional_email', {})
            external_ids = settings.get('external_id', {})
            manually_added = {
                user_id: str(value) == '1'
                for user_id, value in settings.get('added_manually', {}).items()
            }
            disabled_statuses = settings.get('disabled_user', {})
            for user in current_tc_users:
                user_id = int(user['user_id'])
                user['is_enabled'] = not (str(disabled_statuses.get(user_id)) == '1')
            current_roles = self.api.get_user_roles()

            if self._has_custom_fields_to_sync(timecamp_users):
                self._load_custom_field_values(
                    [user_id for user_id in all_user_ids if user_id not in self.config.ignored_user_ids],
                    timecamp_users,
                )
        
        # Build reverse mapping from additional emails
        additional_email_to_user = {}
        for user_id, add_email in additional_emails.items():
            if add_email:
                additional_email_to_user[add_email.lower()] = user_id
        
        # Build reverse mapping from external IDs (only when external ID sync is enabled)
        external_id_to_user = {}
        if not self.config.disable_external_id_sync:
            for user_id, external_id in external_ids.items():
                if external_id:
                    external_id_to_user[str(external_id)] = user_id
        
        # Track processed users to avoid duplicates
        processed_user_ids = set()
        
        # Process each user from the prepared data
        for tc_user_data in timecamp_users:
            email = tc_user_data['timecamp_email'].lower()
            
            # Skip inactive users for creation
            if tc_user_data['timecamp_status'] != 'active':
                logger.debug(f"Skipping inactive user: {email}")
                continue
            
            # Find existing user by primary email or additional email
            existing_user = None
            user_id = None
            matched_by_external_id = False
            
            if email in tc_users_by_email:
                existing_user = tc_users_by_email[email]
                user_id = int(existing_user['user_id'])
            elif email in additional_email_to_user:
                user_id = additional_email_to_user[email]
                # Find the user in tc_users_by_email
                for tc_email, tc_user in tc_users_by_email.items():
                    if int(tc_user['user_id']) == user_id:
                        existing_user = tc_user
                        break
            elif tc_user_data.get('timecamp_external_id') and not self.config.disable_external_id_sync:
                external_id = str(tc_user_data['timecamp_external_id'])
                if external_id in external_id_to_user:
                    user_id = external_id_to_user[external_id]
                    for tc_email, tc_user in tc_users_by_email.items():
                        if int(tc_user['user_id']) == user_id:
                            existing_user = tc_user
                            matched_by_external_id = True
                            break
            
            # Skip if already processed
            if user_id and user_id in processed_user_ids:
                continue
                
            if user_id:
                processed_user_ids.add(user_id)
            
            # Determine target group
            group_breadcrumb = tc_user_data.get('timecamp_groups_breadcrumb', '')
            target_group_id = self.config.root_group_id
            target_group_name = 'root'
            
            if group_breadcrumb and group_breadcrumb in group_structure:
                target_group_id = group_structure[group_breadcrumb]['group_id']
                target_group_name = group_breadcrumb
            elif group_breadcrumb and dry_run:
                # In dry run mode, show the intended breadcrumb even if group doesn't exist
                target_group_name = group_breadcrumb
            elif group_breadcrumb:
                # For actual execution, if group doesn't exist, use root
                target_group_name = 'root'
            
            if existing_user:
                # Update existing user
                self._update_existing_user(
                    existing_user, tc_user_data, target_group_id, target_group_name,
                    additional_emails, external_ids, manually_added, current_roles,
                    matched_by_external_id, dry_run
                )
            else:
                # Create new user
                if not self.config.disable_new_users:
                    self._create_new_user(tc_user_data, target_group_id, target_group_name, dry_run)
                else:
                    logger.info(f"Skipping creation of new user {email} (disable_new_users is enabled)")
        
        # Handle deactivations
        self._handle_deactivations(
            timecamp_users, tc_users_by_email, additional_emails, 
            processed_user_ids, manually_added, dry_run
        )
        
        # Final processing for newly created users
        if not dry_run and self.newly_created_users:
            self._finalize_new_users()
    
    def _update_existing_user(self, existing_user: Dict[str, Any], 
                            tc_user_data: Dict[str, Any],
                            target_group_id: int, target_group_name: str,
                            additional_emails: Dict[int, Optional[str]],
                            external_ids: Dict[int, Optional[str]], 
                            manually_added: Dict[int, bool],
                            current_roles: Dict[str, List[Dict[str, str]]],
                            matched_by_external_id: bool,
                            dry_run: bool) -> None:
        """Update an existing TimeCamp user."""
        user_id = int(existing_user['user_id'])
        email = existing_user['email']
        
        # Skip ignored users
        if user_id in self.config.ignored_user_ids:
            logger.debug(f"Skipping ignored user: {email} (ID: {user_id})")
            return

        # Users already inside a frozen subtree stay as they are.
        # New users and users moving in from other groups are handled before this,
        # because their current group is outside the subtree.
        if str(existing_user.get('group_id')) in self.frozen_subtree_ids:
            logger.info(
                f"Skipping updates for user {email} (ID: {user_id}) "
                f"in frozen group {existing_user.get('group_id')}"
            )
            return
        
        # Skip manually added users if configured
        if self.config.disable_manual_user_updates and manually_added.get(user_id, False):
            logger.info(f"Skipping updates for manually added user: {email} (ID: {user_id}) due to disable_manual_user_updates config.")
            return
        
        updates = {}
        changes = []
        
        # Check name update
        if existing_user['display_name'] != tc_user_data['timecamp_user_name']:
            updates['fullName'] = tc_user_data['timecamp_user_name']
            changes.append(f"name from '{existing_user['display_name']}' to '{tc_user_data['timecamp_user_name']}'")
        
        # Check email update (only when matched by external ID and enabled)
        if self.config.update_email_on_external_id and matched_by_external_id:
            desired_email = tc_user_data['timecamp_email']
            if existing_user['email'].lower() != desired_email.lower():
                updates['email'] = desired_email
                changes.append(f"email from '{existing_user['email']}' to '{desired_email}'")
        
        # Check group update (only if not disabled)
        if not self.config.disable_group_updates and str(existing_user.get('group_id')) != str(target_group_id):
            updates['groupId'] = target_group_id
            changes.append(f"group to '{target_group_name}' (ID: {target_group_id})")
        elif self.config.disable_group_updates and str(existing_user.get('group_id')) != str(target_group_id):
            logger.debug(f"Skipping group update for user {email} due to disable_group_updates config")
        
        # Check role update (only if not disabled)
        if not self.config.disable_role_updates:
            desired_role = tc_user_data['timecamp_role']
            role_map = {'administrator': '1', 'supervisor': '2', 'user': '3', 'guest': '5'}
            desired_role_id = role_map.get(desired_role, '3')
            
            # Get current role for this user in their group
            user_roles = current_roles.get(str(user_id), [])
            current_role_id = None
            for role_assignment in user_roles:
                if str(role_assignment.get('group_id')) == str(existing_user.get('group_id')):
                    current_role_id = role_assignment.get('role_id')
                    break
            
            if current_role_id != desired_role_id:
                updates['role_id'] = desired_role_id
                changes.append(f"role to '{desired_role}'")
        else:
            logger.debug(f"Skipping role update for user {email} due to disable_role_updates config")
        
        # Check if user needs to be re-enabled (using already-fetched is_enabled status)
        if not existing_user.get('is_enabled', True):
            if not dry_run:
                if self.config.persistent_settings:
                    self._queue_user_setting(user_id, email, 'disabled_user', '0')
                    self._queue_user_setting(user_id, email, 'added_manually', '0')
                else:
                    logger.info(f"Re-enabling user {email}")
                    self.api.update_user_setting(user_id, 'disabled_user', '0')
                    logger.info(f"Setting added_manually=0 for user {email} after re-enabling")
                    self.api.update_user_setting(user_id, 'added_manually', '0')
            else:
                logger.info(f"[DRY RUN] Would re-enable user {email}")
                logger.info(f"[DRY RUN] Would set added_manually=0 for user {email} after re-enabling")
        elif self.config.persistent_settings:
            # User is active and already enabled — clear any stale pending entry
            self._clear_pending_for_user(user_id)

        # Apply updates
        if updates:
            if not dry_run:
                logger.info(f"Updating user {email}: {', '.join(changes)}")
                self.api.update_user(user_id, updates, existing_user['group_id'])

                # Always set added_manually to 0 after any update to ensure proper tracking
                if self.config.persistent_settings:
                    self._queue_user_setting(user_id, email, 'added_manually', '0')
                else:
                    logger.info(f"Setting added_manually=0 for user {email} after update")
                    self.api.update_user_setting(user_id, 'added_manually', '0')
            else:
                logger.info(f"[DRY RUN] Would update user {email}: {', '.join(changes)}")
                logger.info(f"[DRY RUN] Would set added_manually=0 for user {email} after update")
        
        # Handle additional email
        if 'timecamp_real_email' in tc_user_data and not self.config.disable_additional_email_sync:
            desired_add_email = tc_user_data['timecamp_real_email']
            effective_primary_email = updates.get('email', existing_user['email'])
            current_add_email = additional_emails.get(user_id)
            if desired_add_email.strip().casefold() == effective_primary_email.strip().casefold():
                logger.info(f"Skipping additional email for user {email}: it matches the primary email")
            elif current_add_email != desired_add_email:
                if not dry_run:
                    logger.info(f"Updating additional email for user {email}")
                    self.api.set_additional_email(user_id, desired_add_email)
                    if self.config.persistent_settings:
                        self._queue_user_setting(user_id, email, 'added_manually', '0')
                    else:
                        logger.info(f"Setting added_manually=0 for user {email} after additional email update")
                        self.api.update_user_setting(user_id, 'added_manually', '0')
                else:
                    logger.info(f"[DRY RUN] Would update additional email for user {email}")
                    logger.info(f"[DRY RUN] Would set added_manually=0 for user {email} after additional email update")
        
        # Handle external ID
        if tc_user_data.get('timecamp_external_id') and not self.config.disable_external_id_sync:
            current_ext_id = external_ids.get(user_id)
            if current_ext_id != tc_user_data['timecamp_external_id']:
                if not dry_run:
                    logger.info(f"Updating external ID for user {email}")
                    self.api.update_user_setting(user_id, 'external_id', tc_user_data['timecamp_external_id'])
                    if self.config.persistent_settings:
                        self._queue_user_setting(user_id, email, 'added_manually', '0')
                    else:
                        logger.info(f"Setting added_manually=0 for user {email} after external ID update")
                        self.api.update_user_setting(user_id, 'added_manually', '0')
                else:
                    logger.info(f"[DRY RUN] Would update external ID for user {email}")
                    logger.info(f"[DRY RUN] Would set added_manually=0 for user {email} after external ID update")

        # Handle custom fields
        if (
            tc_user_data.get('timecamp_custom_fields')
            and not self.config.disable_custom_fields_sync
            and self.custom_field_values is not None
        ):
            custom_fields_changed = self._sync_user_custom_fields(
                user_id, email, tc_user_data['timecamp_custom_fields'],
                self.custom_field_values.get(user_id, {}), dry_run
            )
            if custom_fields_changed:
                if not dry_run:
                    if self.config.persistent_settings:
                        self._queue_user_setting(user_id, email, 'added_manually', '0')
                    else:
                        logger.info(f"Setting added_manually=0 for user {email} after custom fields update")
                        self.api.update_user_setting(user_id, 'added_manually', '0')
                else:
                    logger.info(f"[DRY RUN] Would set added_manually=0 for user {email} after custom fields update")

    def _has_custom_fields_to_sync(self, timecamp_users: List[Dict[str, Any]]) -> bool:
        """Return True when custom field sync is enabled and an active user has custom fields."""
        if self.config.disable_custom_fields_sync:
            return False
        return any(
            user.get('timecamp_custom_fields') and user.get('timecamp_status') == 'active'
            for user in timecamp_users
        )

    def _report_custom_field_problem_once(self, key: str, message: str) -> None:
        """Log a custom field configuration problem only once per sync run."""
        if key not in self.reported_custom_field_problems:
            self.reported_custom_field_problems.add(key)
            logger.warning(message)

    def _load_custom_field_templates(self) -> None:
        """Load TimeCamp user custom field templates once per sync run."""
        if self.custom_field_templates is not None or self.custom_fields_unavailable:
            return

        try:
            templates = self.api.get_custom_field_templates('user')
        except requests.exceptions.RequestException as e:
            logger.error(f"Cannot read TimeCamp user custom fields, custom fields will not be synced: {e}")
            self.custom_fields_unavailable = True
            return

        self.custom_field_templates = {}
        self.custom_field_templates_casefold = {}
        for template in templates:
            name = str(template.get('name', '')).strip()
            self.custom_field_templates[name] = template
            # Two templates that differ only by letter case can only be matched by exact name
            key = name.casefold()
            self.custom_field_templates_casefold[key] = (
                None if key in self.custom_field_templates_casefold else template
            )
        logger.info(f"Loaded {len(templates)} TimeCamp user custom field(s)")

    def _find_custom_field_template(self, name: str) -> Optional[Dict[str, Any]]:
        """Find a TimeCamp user custom field template by name."""
        self._load_custom_field_templates()
        if self.custom_field_templates is None:
            return None

        template = (
            self.custom_field_templates.get(name)
            or self.custom_field_templates_casefold.get(name.casefold())
        )
        if template is None:
            available = ', '.join(f"'{n}'" for n in sorted(self.custom_field_templates)) or '(none)'
            self._report_custom_field_problem_once(
                f"missing:{name}",
                f"TimeCamp user custom field '{name}' was not found, its values will not be synced. "
                f"Create it in TimeCamp or fix the custom field mapping. Available user custom fields: {available}"
            )
        return template

    def _load_custom_field_values(self, user_ids: List[int], timecamp_users: List[Dict[str, Any]]) -> None:
        """Load current custom field values of TimeCamp users in bulk."""
        names = {
            name
            for user in timecamp_users
            if user.get('timecamp_status') == 'active'
            for name in (user.get('timecamp_custom_fields') or {})
        }
        templates = [self._find_custom_field_template(name) for name in sorted(names)]
        template_ids = sorted({int(template['id']) for template in templates if template})
        if self.custom_fields_unavailable:
            return
        if not template_ids or not user_ids:
            self.custom_field_values = {}
            return

        try:
            self.custom_field_values = self.api.get_custom_field_values('user', user_ids, template_ids)
        except requests.exceptions.RequestException as e:
            logger.error(f"Cannot read TimeCamp user custom field values, custom fields will not be synced: {e}")
            self.custom_fields_unavailable = True
            return
        logger.info(f"Loaded custom field values for {len(self.custom_field_values)} TimeCamp user(s)")

    def _sync_user_custom_fields(self, user_id: int, email: str,
                                 desired_fields: Dict[str, Optional[str]],
                                 current_values: Dict[int, Optional[str]],
                                 dry_run: bool) -> bool:
        """Apply source custom field values to one TimeCamp user.

        A string value sets the field and None clears it. Returns True when a value changed.
        """
        changed = False

        for name, desired in desired_fields.items():
            template = self._find_custom_field_template(name)
            if template is None:
                continue

            template_id = int(template['id'])
            field_type = template.get('fieldType', 'string')
            current = current_values.get(template_id)
            if custom_field_values_equal(current, desired, field_type):
                continue

            if desired is None and template.get('required'):
                self._report_custom_field_problem_once(
                    f"required:{name}",
                    f"TimeCamp custom field '{name}' is required, so the sync does not clear it "
                    f"for users with an empty source value"
                )
                continue
            if desired is not None and field_type == 'number' and not is_valid_number(desired):
                logger.warning(f"Skipping custom field '{name}' for user {email}: '{desired}' is not a number")
                continue

            change = (
                f"custom field '{name}' for user {email} from "
                f"'{current if current is not None else '(empty)'}' to "
                f"'{desired if desired is not None else '(empty)'}'"
            )
            if dry_run:
                logger.info(f"[DRY RUN] Would update {change}")
                changed = True
                continue

            try:
                logger.info(f"Updating {change}")
                if desired is None:
                    self.api.unassign_custom_field_value(template_id, user_id)
                else:
                    self.api.assign_custom_field_value(template_id, user_id, desired)
                changed = True
            except requests.exceptions.RequestException as e:
                logger.error(f"Failed to update {change}: {e}")

        return changed
    
    def _create_new_user(self, tc_user_data: Dict[str, Any], 
                        target_group_id: int, target_group_name: str,
                        dry_run: bool) -> None:
        """Create a new user in TimeCamp."""
        email = tc_user_data['timecamp_email']
        name = tc_user_data['timecamp_user_name']
        
        if not dry_run:
            logger.info(f"Creating new user: {email} ({name}) in group '{target_group_name}'")
            response = self.api.add_user(email, name, target_group_id)
            logger.debug(f"User creation response: {response}")
            
            # Store for later processing
            self.newly_created_users.append({
                'email': email,
                'name': name,
                'group_id': target_group_id,
                'real_email': tc_user_data.get('timecamp_real_email'),
                'external_id': tc_user_data.get('timecamp_external_id'),
                'role': tc_user_data.get('timecamp_role', 'user'),
                'custom_fields': tc_user_data.get('timecamp_custom_fields')
            })
        else:
            logger.info(f"[DRY RUN] Would create user: {email} in group '{target_group_name}'")
    
    def _handle_deactivations(self, timecamp_users: List[Dict[str, Any]],
                            tc_users_by_email: Dict[str, Dict[str, Any]],
                            additional_emails: Dict[int, Optional[str]],
                            processed_user_ids: Set[int],
                            manually_added: Dict[int, bool],
                            dry_run: bool) -> None:
        """Handle deactivation of users not in the prepared data or marked inactive."""
        # Create a set of all emails from prepared data (both active and inactive)
        prepared_emails = {user['timecamp_email'].lower() for user in timecamp_users}
        
        # Also create a mapping for inactive users
        inactive_users = {
            user['timecamp_email'].lower(): user 
            for user in timecamp_users 
            if user['timecamp_status'] != 'active'
        }
        
        for email, tc_user in tc_users_by_email.items():
            user_id = int(tc_user['user_id'])
            
            # Skip ignored users
            if user_id in self.config.ignored_user_ids:
                continue

            # Frozen users are disabled in place and are not moved to the disabled group.
            move_to_disabled_group = (
                self.config.disabled_users_group_id > 0
                and str(tc_user.get('group_id')) not in self.frozen_subtree_ids
            )
            
            # Move already disabled users to disabled group if configured
            if not tc_user.get('is_enabled', True):
                # Clear any stale pending entry — user is already disabled and not in active source
                if self.config.persistent_settings:
                    self._clear_pending_for_user(user_id)
                if move_to_disabled_group:
                    if str(tc_user.get('group_id')) == str(self.config.disabled_users_group_id):
                        logger.debug(
                            f"Skipping move for already disabled user {email} "
                            f"(already in disabled group ID: {self.config.disabled_users_group_id})"
                        )
                    elif not dry_run:
                        logger.info(
                            f"Moving already disabled user {email} to disabled group (ID: {self.config.disabled_users_group_id})"
                        )
                        self.api.update_user(
                            user_id, {'groupId': self.config.disabled_users_group_id}, tc_user.get('group_id')
                        )
                        if self.config.persistent_settings:
                            self._queue_user_setting(user_id, email, 'added_manually', '0')
                        else:
                            logger.info(f"Setting added_manually=0 for user {email} after move to disabled group")
                            self.api.update_user_setting(user_id, 'added_manually', '0')
                    else:
                        logger.info(
                            f"[DRY RUN] Would move already disabled user {email} to disabled group (ID: {self.config.disabled_users_group_id})"
                        )
                continue
            
            # Skip if already processed (matched by additional email)
            if user_id in processed_user_ids:
                continue
            
            # Determine if user should be deactivated
            should_deactivate = False
            reason = ""
            
            if email in inactive_users:
                # User is marked as inactive in prepared data
                inactive_user = inactive_users[email]
                should_deactivate = True
                reason = (
                    "marked as inactive in source "
                    f"(timecamp_status={inactive_user.get('timecamp_status')!r})"
                )
            elif email not in prepared_emails:
                # Check if user has additional email that matches
                add_email = additional_emails.get(user_id)
                add_email_found = bool(add_email and add_email.lower() in prepared_emails)
                if not add_email_found:
                    should_deactivate = True
                    reason = (
                        "not present in source by primary or additional email "
                        f"(primary_email_found=False, additional_email={add_email or '(none)'!r}, "
                        f"additional_email_found={add_email_found})"
                    )
            
            if should_deactivate:
                # Skip manually added users if configured, but log the actual deactivation trigger.
                if self.config.disable_manual_user_updates and manually_added.get(user_id, False):
                    logger.info(
                        f"Skipping deactivation for manually added user: {email} "
                        f"(ID: {user_id}; reason: {reason}) "
                        "due to disable_manual_user_updates config."
                    )
                    continue

                if self.config.disable_user_deactivation:
                    # Clear any stale pending entry — deactivation is explicitly disabled
                    if self.config.persistent_settings:
                        self._clear_pending_for_user(user_id)
                    logger.info(f"Skipping deactivation for user {email} ({reason}) due to disable_user_deactivation config.")
                    if move_to_disabled_group:
                        if str(tc_user.get('group_id')) == str(self.config.disabled_users_group_id):
                            logger.debug(
                                f"Skipping move for user {email} "
                                f"(already in disabled group ID: {self.config.disabled_users_group_id})"
                            )
                        elif not dry_run:
                            logger.info(f"Moving user {email} to disabled group (ID: {self.config.disabled_users_group_id}) without deactivation")
                            self.api.update_user(user_id, {'groupId': self.config.disabled_users_group_id}, tc_user['group_id'])
                            if self.config.persistent_settings:
                                self._queue_user_setting(user_id, email, 'added_manually', '0')
                            else:
                                logger.info(f"Setting added_manually=0 for user {email} after move to disabled group")
                                self.api.update_user_setting(user_id, 'added_manually', '0')
                        else:
                            logger.info(f"[DRY RUN] Would move user {email} to disabled group (ID: {self.config.disabled_users_group_id}) without deactivation")
                    continue

                if not dry_run:
                    if self.config.persistent_settings:
                        self._queue_user_setting(user_id, email, 'disabled_user', '1')
                        self._queue_user_setting(user_id, email, 'added_manually', '0')
                    else:
                        logger.info(f"Deactivating user {email} ({reason})")
                        self.api.update_user_setting(user_id, 'disabled_user', '1')
                        logger.info(f"Setting added_manually=0 for user {email} after deactivation")
                        self.api.update_user_setting(user_id, 'added_manually', '0')

                    # Move to disabled users group if configured
                    if move_to_disabled_group:
                        if str(tc_user.get('group_id')) == str(self.config.disabled_users_group_id):
                            logger.debug(
                                f"Skipping move for deactivated user {email} "
                                f"(already in disabled group ID: {self.config.disabled_users_group_id})"
                            )
                        else:
                            logger.info(f"Moving deactivated user {email} to disabled group (ID: {self.config.disabled_users_group_id})")
                            self.api.update_user(user_id, {'groupId': self.config.disabled_users_group_id}, tc_user['group_id'])

                else:
                    logger.info(f"[DRY RUN] Would deactivate user {email} ({reason})")
                    if move_to_disabled_group:
                        if str(tc_user.get('group_id')) == str(self.config.disabled_users_group_id):
                            logger.debug(
                                f"[DRY RUN] Skipping move for deactivated user {email} "
                                f"(already in disabled group ID: {self.config.disabled_users_group_id})"
                            )
                        else:
                            logger.info(f"[DRY RUN] Would move deactivated user {email} to disabled group (ID: {self.config.disabled_users_group_id})")
    
    def _finalize_new_users(self) -> None:
        """Apply final settings to newly created users.

        Retries fetching the user list if any newly created users are not found,
        as the API may have a propagation delay after user creation.
        If persistent_settings is enabled, unfound users are saved for the next run.
        """
        logger.info("Finalizing newly created users...")

        max_retries = 3
        retry_delay = 60  # seconds
        remaining_users = list(self.newly_created_users)

        for attempt in range(1, max_retries + 1):
            # Fetch updated user list
            current_tc_users = self.api.get_users()
            tc_users_by_email = {user['email'].lower(): user for user in current_tc_users}

            not_found_users = []

            for new_user in remaining_users:
                email = new_user['email'].lower()
                tc_user = tc_users_by_email.get(email)

                if tc_user:
                    self._apply_new_user_settings(new_user, tc_user)
                else:
                    not_found_users.append(new_user)

            if not not_found_users:
                break

            if attempt < max_retries:
                not_found_emails = [u['email'] for u in not_found_users]
                logger.warning(
                    f"Could not find {len(not_found_users)} newly created user(s) "
                    f"(attempt {attempt}/{max_retries}): {', '.join(not_found_emails)}. "
                    f"Retrying in {retry_delay}s..."
                )
                time.sleep(retry_delay)
                remaining_users = not_found_users
            else:
                for user in not_found_users:
                    if self.config.persistent_settings:
                        self._queue_pending_new_user(user)
                        logger.warning(
                            f"Could not find newly created user {user['email']} after "
                            f"{max_retries} attempts — saved for next run"
                        )
                    else:
                        logger.warning(
                            f"Could not find newly created user {user['email']} in final processing "
                            f"after {max_retries} attempts"
                        )

    def _apply_new_user_settings(self, new_user: Dict[str, Any], tc_user: Dict[str, Any]) -> None:
        """Apply final settings to a single newly created user."""
        email = new_user['email'].lower()
        user_id = int(tc_user['user_id'])
        logger.info(f"Applying final settings to new user {email} (ID: {user_id})")

        # Set role if not default
        role = new_user.get('role', 'user')
        if role != 'user':
            role_map = {'administrator': '1', 'supervisor': '2', 'user': '3', 'guest': '5'}
            role_id = role_map.get(role, '3')
            logger.info(f"Setting {role} role for new user {email}")
            self.api.update_user(user_id, {'role_id': role_id}, new_user['group_id'])

        # Set additional email if present
        real_email = new_user.get('real_email')
        if real_email and real_email.strip().casefold() == email.strip().casefold():
            logger.info(f"Skipping additional email for new user {email}: it matches the primary email")
        elif real_email:
            logger.info(f"Setting additional email for new user {email}")
            self.api.set_additional_email(user_id, real_email)

        # Set external ID if present
        if new_user.get('external_id') and not self.config.disable_external_id_sync:
            logger.info(f"Setting external ID for new user {email}")
            self.api.update_user_setting(user_id, 'external_id', new_user['external_id'])

        # Set custom fields if present
        if new_user.get('custom_fields') and not self.config.disable_custom_fields_sync:
            self._sync_user_custom_fields(user_id, email, new_user['custom_fields'], {}, dry_run=False)

        # Always set added_manually=0 after all settings are applied
        if self.config.persistent_settings:
            self._queue_user_setting(user_id, email, 'added_manually', '0')
        else:
            logger.info(f"Setting added_manually=0 for new user {email}")
            self.api.update_user_setting(user_id, 'added_manually', '0')

    def _load_pending_new_users(self) -> List[Dict[str, Any]]:
        """Load pending new users from persistent storage."""
        try:
            if file_exists(PENDING_NEW_USERS_FILE):
                data = load_json_file(PENDING_NEW_USERS_FILE)
                logger.info(f"Loaded {len(data)} pending new user(s) from {PENDING_NEW_USERS_FILE}")
                return data
        except Exception as e:
            logger.warning(f"Failed to load pending new users file: {e}")
        return []

    def _save_pending_new_users(self, users: List[Dict[str, Any]]) -> None:
        """Save pending new users to persistent storage."""
        save_json_file(users, PENDING_NEW_USERS_FILE)

    def _queue_pending_new_user(self, new_user: Dict[str, Any]) -> None:
        """Queue a new user for finalization on the next run."""
        pending = self._load_pending_new_users()
        # Avoid duplicates by email
        existing_emails = {u['email'].lower() for u in pending}
        if new_user['email'].lower() not in existing_emails:
            pending.append(new_user)
            self._save_pending_new_users(pending)
            logger.info(f"Queued pending new user {new_user['email']} for next run")

    def _process_pending_new_users(self, dry_run: bool = False) -> None:
        """Process pending new users from previous runs.

        Looks up each pending user by email in the current TimeCamp user list
        and applies final settings if found.
        """
        pending = self._load_pending_new_users()
        if not pending:
            logger.info("No pending new users to process")
            return

        logger.info(f"Processing {len(pending)} pending new user(s) from previous run(s)...")

        current_tc_users = self.api.get_users()
        tc_users_by_email = {user['email'].lower(): user for user in current_tc_users}

        still_pending = []

        for new_user in pending:
            email = new_user['email'].lower()
            tc_user = tc_users_by_email.get(email)

            if tc_user:
                if not dry_run:
                    self._apply_new_user_settings(new_user, tc_user)
                    logger.info(f"Successfully applied pending settings for user {email}")
                else:
                    logger.info(f"[DRY RUN] Would apply pending settings for user {email}")
            else:
                logger.warning(f"Pending new user {email} still not found in TimeCamp — keeping for next run")
                still_pending.append(new_user)

        self._save_pending_new_users(still_pending)

    def _load_pending_settings(self) -> Dict[str, Any]:
        """Load pending user settings from persistent storage."""
        try:
            if file_exists(PENDING_SETTINGS_FILE):
                data = load_json_file(PENDING_SETTINGS_FILE)
                logger.info(f"Loaded {len(data)} pending user setting(s) from {PENDING_SETTINGS_FILE}")
                return data
        except Exception as e:
            logger.warning(f"Failed to load pending settings file: {e}")
        return {}

    def _save_pending_settings(self) -> None:
        """Save pending user settings to persistent storage."""
        save_json_file(self.pending_settings, PENDING_SETTINGS_FILE)

    def _queue_user_setting(self, user_id: int, email: str, name: str, value: str) -> None:
        """Queue a user setting change for later processing."""
        key = str(user_id)
        if key not in self.pending_settings:
            self.pending_settings[key] = {
                'user_id': user_id,
                'email': email,
                'settings': {}
            }
        self.pending_settings[key]['settings'][name] = value
        self._save_pending_settings()
        logger.info(f"Queued {name}={value} for user {email} (ID: {user_id})")

    def _clear_pending_for_user(self, user_id: int) -> None:
        """Clear stale disabled_user entry from pending settings. Keeps other settings like added_manually."""
        key = str(user_id)
        if key not in self.pending_settings:
            return
        settings = self.pending_settings[key].get('settings', {})
        if 'disabled_user' not in settings:
            return
        del settings['disabled_user']
        if not settings:
            del self.pending_settings[key]
        self._save_pending_settings()
        logger.debug(f"Cleared stale disabled_user pending setting for user (ID: {user_id})")

    def _process_pending_settings(self, dry_run: bool = False) -> None:
        """Process all pending user setting changes at end of sync."""
        if not self.pending_settings:
            logger.info("No pending user settings to process")
            return

        logger.info(f"Processing {len(self.pending_settings)} pending user setting(s)...")

        for user_id_str in list(self.pending_settings.keys()):
            entry = self.pending_settings[user_id_str]
            user_id = entry['user_id']
            email = entry['email']
            settings = entry.get('settings', {})

            if not dry_run:
                try:
                    for name, value in settings.items():
                        logger.info(f"Applying pending {name}={value} for user {email} (ID: {user_id})")
                        self.api.update_user_setting(user_id, name, value)

                    # Delete from pending immediately after successful processing
                    del self.pending_settings[user_id_str]
                    self._save_pending_settings()
                    logger.info(f"Successfully applied and removed pending settings for user {email} (ID: {user_id})")
                except Exception as e:
                    logger.error(f"Failed to apply pending settings for user {email} (ID: {user_id}): {e}")
            else:
                for name, value in settings.items():
                    logger.info(f"[DRY RUN] Would apply pending {name}={value} for user {email} (ID: {user_id})")

    def _kept_group_ids(self, groups: List[Dict[str, Any]]) -> Set[str]:
        """Groups that cleanup never deletes: manual groups, and frozen groups with all their subgroups."""
        return (
            collect_subtree_group_ids(groups, self.config.frozen_group_ids)
            | {str(group_id) for group_id in self.config.manual_group_ids}
        )

    def _delete_empty_groups(
        self,
        candidate_ids: Iterable[str],
        all_groups: List[Dict[str, Any]],
        all_users: List[Dict[str, Any]],
        dry_run: bool,
        label: str,
        keep_reason: Callable[[str], Optional[str]] = lambda group_id: None,
    ) -> int:
        """Delete empty candidate groups, deepest first. Return how many were (or would be) deleted.

        A group is empty when no user is in it, also no disabled user, and it has
        no subgroup left. A parent becomes empty when all its subgroups are deleted.
        keep_reason returns why an empty group must stay, or None.
        """
        groups_by_id = {str(group['group_id']): group for group in all_groups}
        children: Dict[str, List[str]] = {}
        for group in all_groups:
            children.setdefault(str(group.get('parent_id', '0')), []).append(str(group['group_id']))
        groups_with_users = {str(user.get('group_id', '0')) for user in all_users}

        removed: Set[str] = set()
        for group_id in sorted(candidate_ids, key=lambda gid: (-group_depth(gid, groups_by_id), gid)):
            if group_id in groups_with_users:
                continue
            if any(child_id not in removed for child_id in children.get(group_id, [])):
                continue

            group_name = groups_by_id[group_id]['name'] if group_id in groups_by_id else group_id
            reason = keep_reason(group_id)
            if reason:
                logger.info(f"Skipping {reason}: '{group_name}' (ID: {group_id})")
                continue

            if dry_run:
                logger.info(f"[DRY RUN] Would remove {label}: '{group_name}' (ID: {group_id})")
                removed.add(group_id)
                continue

            logger.info(f"Removing {label}: '{group_name}' (ID: {group_id})")
            try:
                self.api.delete_group(int(group_id))
                removed.add(group_id)
            except Exception as e:
                logger.warning(f"Failed to remove {label} '{group_name}' (ID: {group_id}): {e}")

        return len(removed)

    def _remove_empty_groups(
        self,
        dry_run: bool = False,
        protected_group_ids: Optional[Set[str]] = None,
    ) -> None:
        """Remove obsolete empty groups under root_group_id, bottom-up.

        Recursively removes leaf groups that have no users assigned.
        If removing a leaf makes its parent empty (no users and no remaining children),
        the parent is removed too. Groups required by the current source hierarchy are
        protected even when user updates are disabled and they are temporarily empty.
        The disabled users group, manual groups, and frozen groups with their
        subgroups are kept too.
        """
        all_groups = self.api.get_groups()
        all_users = self.api.get_users(include_enabled=False)

        root_group_id = str(self.config.root_group_id)
        descendants = collect_subtree_group_ids(all_groups, {root_group_id}) - {root_group_id}
        if not descendants:
            logger.debug("No descendant groups found under root group, nothing to clean up")
            return

        required_ids = {str(group_id) for group_id in (protected_group_ids or set())}
        kept_ids = self._kept_group_ids(all_groups)
        disabled_users_group_id = (
            str(self.config.disabled_users_group_id)
            if self.config.disabled_users_group_id
            else None
        )

        def keep_reason(group_id: str) -> Optional[str]:
            if group_id in required_ids:
                return "source-required empty group"
            if group_id == disabled_users_group_id:
                return "empty disabled users group"
            if group_id in kept_ids:
                return "empty manual or frozen group"
            return None

        removed_count = self._delete_empty_groups(
            descendants, all_groups, all_users, dry_run, "empty group", keep_reason
        )
        if removed_count > 0:
            logger.info(f"{'Would remove' if dry_run else 'Removed'} {removed_count} empty group(s)")
        else:
            logger.info("No empty groups found to remove")

    def _remove_empty_manual_group_copies(self, dry_run: bool = False) -> None:
        """Delete empty copies of groups that are inside a manual group.

        A copy is a group outside a manual group at the place a source path
        points to, for example Region/Team_A next to Region/Manual_Group/Team_A,
        together with its subgroups. Sync does not use copies and moves their
        active users into the group inside. Only copies under
        TIMECAMP_ROOT_GROUP_ID are deleted. Same-name groups at other places,
        manual groups, frozen groups with their subgroups, and the disabled
        users group stay.
        """
        if not self.config.manual_group_ids:
            return

        all_groups = self.api.get_groups()
        view = self._group_view(all_groups)
        if not view.copy_of:
            return

        root_group_id = str(self.config.root_group_id)
        under_root = collect_subtree_group_ids(all_groups, {root_group_id}) - {root_group_id}
        candidates = (
            (collect_subtree_group_ids(all_groups, view.copy_of) & under_root)
            - self._kept_group_ids(all_groups)
            - {str(self.config.disabled_users_group_id)}
        )
        if not candidates:
            return

        all_users = self.api.get_users(include_enabled=False)
        removed_count = self._delete_empty_groups(
            candidates, all_groups, all_users, dry_run, "empty duplicate group"
        )
        if removed_count > 0:
            logger.info(
                f"{'Would remove' if dry_run else 'Removed'} {removed_count} empty duplicate group(s)"
            )

    def sync(self, timecamp_users: List[Dict[str, Any]], dry_run: bool = False) -> None:
        """Main synchronization method."""
        logger.info(f"Starting synchronization with {len(timecamp_users)} users")

        # Load any existing pending settings from previous runs
        if self.config.persistent_settings:
            self.pending_settings = self._load_pending_settings()

        # Step 1: Get required groups
        required_groups = self._get_required_groups(timecamp_users)
        logger.info(f"Found {len(required_groups)} unique group paths")

        # Step 2: Sync groups
        logger.info("Synchronizing group structure...")
        group_structure = self._sync_groups(required_groups, dry_run)

        # Step 3: Sync users
        logger.info("Synchronizing users...")
        self._sync_users(timecamp_users, group_structure, dry_run)

        # Delete empty copies of groups that are inside a manual group, for example
        # copies an earlier sync made before the manual group was configured.
        self._remove_empty_manual_group_copies(dry_run)

        # Step 4: Remove empty groups if configured
        if self.config.remove_empty_groups:
            logger.info("Removing empty groups...")
            required_group_ids = {
                str(group_structure[path]['group_id'])
                for path in required_groups
                if path in group_structure
            }
            self._remove_empty_groups(dry_run, required_group_ids)

        # Step 5: Process pending new users from previous runs
        if self.config.persistent_settings:
            logger.info("Processing pending new users...")
            self._process_pending_new_users(dry_run)

        # Step 6: Process pending disabled_user settings
        if self.config.persistent_settings:
            logger.info("Processing pending user settings...")
            self._process_pending_settings(dry_run)

        logger.info("Synchronization completed successfully")


def main():
    """Main function."""
    parser = argparse.ArgumentParser(
        description="Synchronize users and groups with TimeCamp (Version 2)"
    )
    parser.add_argument("--dry-run", action="store_true",
                      help="Simulate actions without making changes")
    parser.add_argument("--debug", action="store_true",
                      help="Enable debug logging")
    parser.add_argument("--input", default="var/timecamp_users.json",
                      help="Input file name (default: var/timecamp_users.json)")
    
    args = parser.parse_args()
    
    # Update logger with debug setting
    global logger
    logger = setup_logger('timecamp_sync_v2', args.debug)
    
    try:
        # Load configuration
        config = TimeCampConfig.from_env()
        logger.info("Loaded configuration")
        # Log all environment variables used by this script
        logger.info("=== timecamp_sync_users configuration ===")
        logger.info(f"  TIMECAMP_API_KEY = {obfuscate_secret(os.getenv('TIMECAMP_API_KEY'))}")
        logger.info(f"  TIMECAMP_DOMAIN = {os.getenv('TIMECAMP_DOMAIN', 'app.timecamp.com')}")
        logger.info(f"  TIMECAMP_SSL_VERIFY = {os.getenv('TIMECAMP_SSL_VERIFY', 'false')}")
        logger.info(f"  TIMECAMP_ROOT_GROUP_ID = {config.root_group_id}")
        logger.info(f"  TIMECAMP_DISABLE_GROUPS_CREATION = {config.disable_groups_creation}")
        logger.info(f"  TIMECAMP_DISABLE_NEW_USERS = {config.disable_new_users}")
        logger.info(f"  TIMECAMP_DISABLE_GROUP_UPDATES = {config.disable_group_updates}")
        logger.info(f"  TIMECAMP_DISABLE_ROLE_UPDATES = {config.disable_role_updates}")
        logger.info(f"  TIMECAMP_DISABLE_EXTERNAL_ID_SYNC = {config.disable_external_id_sync}")
        logger.info(f"  TIMECAMP_DISABLE_ADDITIONAL_EMAIL_SYNC = {config.disable_additional_email_sync}")
        logger.info(f"  TIMECAMP_DISABLE_CUSTOM_FIELDS_SYNC = {config.disable_custom_fields_sync}")
        logger.info(f"  TIMECAMP_UPDATE_EMAIL_ON_EXTERNAL_ID = {config.update_email_on_external_id}")
        logger.info(f"  TIMECAMP_DISABLE_MANUAL_USER_UPDATES = {config.disable_manual_user_updates}")
        logger.info(f"  TIMECAMP_DISABLE_USER_DEACTIVATION = {config.disable_user_deactivation}")
        logger.info(f"  TIMECAMP_DISABLED_USERS_GROUP_ID = {config.disabled_users_group_id}")
        logger.info(f"  TIMECAMP_IGNORED_USER_IDS = {config.ignored_user_ids or '(not set)'}")
        logger.info(f"  TIMECAMP_REPLACE_EMAIL_DOMAIN = {config.replace_email_domain or '(not set)'}")
        logger.info(f"  TIMECAMP_REMOVE_EMPTY_GROUPS = {config.remove_empty_groups}")
        logger.info(f"  TIMECAMP_SYNC_PERSISTENT_SETTINGS = {config.persistent_settings}")
        logger.info(f"  TIMECAMP_MANUAL_GROUP_IDS = {format_ids(config.manual_group_ids)}")
        logger.info(f"  TIMECAMP_FROZEN_GROUP_IDS = {format_ids(config.frozen_group_ids)}")
        logger.info("==========================================")
        
        # Check if input file exists
        if not file_exists(args.input):
            logger.error(f"Input file not found: {args.input}")
            logger.error("Please run prepare_timecamp_data.py first to generate the input file")
            return 1
        
        # Load prepared TimeCamp users
        timecamp_users = load_json_file(args.input)
        
        logger.info(f"Loaded {len(timecamp_users)} users from {args.input}")
        
        # Initialize API and synchronizer
        api = TimeCampAPI(config)
        synchronizer = TimeCampSynchronizer(api, config)
        
        # Perform synchronization
        logger.info("BY DEFAULT IF ACCOUNT DOESN'T HAVE ENOUGH PAID SEATS, THEY WILL BE ADDED AUTOMATICALLY")
        synchronizer.sync(timecamp_users, args.dry_run)
        
        return 0
        
    except Exception as e:
        logger.error(f"Error during synchronization: {str(e)}")
        raise


if __name__ == "__main__":
    exit(main())
