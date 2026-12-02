# SPDX-FileCopyrightText: 2024 Stichting Health-RI
#
# SPDX-License-Identifier: Apache-2.0

import ckan.plugins.toolkit as toolkit
from ckan import authz, model

from ckanext.gdi_userportal import profile_visibility


@toolkit.chained_auth_function
@toolkit.auth_allow_anonymous_access
def package_show(next_auth, context, data_dict=None):
    '''
    A dataset of a harvest source whose metadata profile is not enabled is not found, except for sysadmins
    (see profile_visibility). The harvester and the indexer skip authorisation (ignore_auth) and see everything.

    The check runs for every call that names a dataset, whether through ``context['package']`` or only through
    ``data_dict['id']``: resource views reach this function with the id alone. A call that names no dataset
    is left to CKAN.
    '''
    if authz.is_sysadmin(context.get('user')):
        return next_auth(context, data_dict)
    package_id = _package_id(context, data_dict)
    if package_id is not None and profile_visibility.is_hidden(
        model.Session, profile_visibility.configured_profiles(toolkit.config), package_id
    ):
        raise toolkit.ObjectNotFound(toolkit._('Dataset not found'))
    return next_auth(context, data_dict)


def _package_id(context, data_dict):
    """The id of the dataset the call is about, or None when it names none.

    A reference that does not resolve is "not found" here, the same answer CKAN gives: it is never passed on
    as if there were nothing to check.
    """
    package = context.get('package')
    if package is not None:
        return package.id
    reference = (data_dict or {}).get('id')
    if not reference:
        return None
    package = model.Package.get(reference)
    if package is None:
        raise toolkit.ObjectNotFound(toolkit._('Dataset not found'))
    return package.id


@toolkit.chained_auth_function
@toolkit.auth_allow_anonymous_access
def config_option_show(next_auth, context, data_dict=None):
    '''
    Change the original Auth function (ust for Sysadmins),
    To Allow for ignore_auth functionality (Originally set in ckanext-notifications)
    To allow the "ckanext.gdi_userportal.intro_text" Config Option to be publicly accessible
    '''
    if data_dict is None:
        data_dict = {}

    if context.get('ignore_auth', False) or data_dict.get('key') == 'ckanext.gdi_userportal.intro_text':
        return {'success': True}

    return next_auth(context, data_dict)


@toolkit.auth_allow_anonymous_access
def gdi_filter_help_texts_show(context, data_dict=None):
    return {"success": True}


@toolkit.auth_allow_anonymous_access
def gdi_dataset_help_texts_show(context, data_dict=None):
    return {"success": True}


@toolkit.auth_allow_anonymous_access
def gdi_metadata_profile_conformance(context, data_dict=None):
    # Reading the dataset is checked by the package_show call inside the action.
    return {"success": True}


def gdi_terms_to_translate(context, data_dict=None):
    # Sysadmins pass before this runs; the harvester calls the action without authorisation checks.
    return {"success": False, "msg": toolkit._("Only sysadmins can list the terms of a dataset to translate")}


def gdi_metadata_profile_conformance_report(context, data_dict=None):
    # Sysadmins pass before this runs; the report lists every dataset, private ones included.
    return {"success": False, "msg": toolkit._("Only sysadmins can read the metadata profile conformance report")}
