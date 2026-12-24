from django.contrib.auth.admin import GroupAdmin, UserAdmin
from django.contrib.auth.models import User, Group
from django.contrib.admin import AdminSite
from django.utils.translation import gettext_lazy as _
from django.urls import path
from django.conf import settings
from core.models.agent import TestAgent
from utils.modelAdmin_utils import (
    AGENT_MODELS,
    get_agent_capabilities,
    status_icon,
)
from django.shortcuts import redirect, render

from core.models import Entry, Feed, Filter, Tag, Digest, EntryTaskState


class CoreAdminSite(AdminSite):
    site_header = _("RSSBox Admin")
    site_title = _("RSSBox")
    index_title = _("Dashboard")

    def get_urls(self):
        urls = super().get_urls()
        custom_urls = [
            path("agent/add", self.admin_view(agent_add), name="agent_add"),
            path("agent/list", self.admin_view(agent_list), name="agent_list"),
        ]
        return custom_urls + urls

    def get_app_list(self, request, app_label=None):
        app_list = [
            {
                "name": "",
                "app_label": "core",
                "app_url": "/core/",
                "has_module_perms": True,
                "models": [
                    {
                        "model": Feed,
                        "name": "Feeds",
                        "object_name": "Feed",
                        "perms": {
                            "add": True,
                            "change": True,
                            "delete": True,
                            "view": True,
                        },
                        "admin_url": "/core/feed/",
                        "add_url": "/core/feed/add/",
                        "view_only": False,
                    },
                    {
                        "model": Tag,
                        "name": "Tags",
                        "object_name": "Tag",
                        "perms": {
                            "add": True,
                            "change": True,
                            "delete": True,
                            "view": True,
                        },
                        "admin_url": "/core/tag/",
                        "add_url": "/core/tag/add/",
                        "view_only": False,
                    },
                    {
                        "model": Digest,
                        "name": "Digests",
                        "object_name": "Digest",
                        "perms": {
                            "add": True,
                            "change": True,
                            "delete": True,
                            "view": True,
                        },
                        "admin_url": "/core/digest/",
                        "add_url": "/core/digest/add/",
                        "view_only": False,
                    },
                    {
                        "model": Entry,
                        "name": _("Entries"),
                        "object_name": "Entry",
                        "perms": {
                            "add": False,
                            "change": True,
                            "delete": False,
                            "view": True,
                        },
                        "admin_url": "/core/entry/",
                        "view_only": False,
                    },
                    {
                        "model": EntryTaskState,
                        "name": _("Entry Tasks"),
                        "object_name": "EntryTaskState",
                        "perms": {
                            "add": False,
                            "change": True,
                            "delete": True,
                            "view": True,
                        },
                        "admin_url": "/core/entrytaskstate/",
                        "view_only": False,
                    },
                ],
            },
            {
                "name": "",
                "app_label": "core",
                "models": [
                    {
                        "name": _("Agents"),
                        "object_name": "Agent",
                        "admin_url": "/agent/list",
                        "add_url": "/agent/add",
                    },
                    {
                        "model": Filter,
                        "name": "Filters",
                        "object_name": "Filter",
                        "perms": {
                            "add": True,
                            "change": True,
                            "delete": True,
                            "view": True,
                        },
                        "admin_url": "/core/filter/",
                        "add_url": "/core/filter/add/",
                        "view_only": False,
                    },
                ],
            },
        ]

        # Add User and Group models if USER_MANAGEMENT is enabled
        if settings.USER_MANAGEMENT:
            app_list.append(
                {
                    "name": "",
                    "app_label": "auth",
                    "app_url": "/auth/",
                    "has_module_perms": True,
                    "models": [
                        {
                            "model": User,
                            "name": "Users",
                            "object_name": "User",
                            "perms": {
                                "add": True,
                                "change": True,
                                "delete": True,
                                "view": True,
                            },
                            "admin_url": "/auth/user/",
                            "add_url": "/auth/user/add/",
                            "view_only": False,
                        },
                        {
                            "model": Group,
                            "name": "Groups",
                            "object_name": "Group",
                            "perms": {
                                "add": True,
                                "change": True,
                                "delete": True,
                                "view": True,
                            },
                            "admin_url": "/auth/group/",
                            "add_url": "/auth/group/add/",
                            "view_only": False,
                        },
                    ],
                }
            )

        return app_list


def _agent_models():
    if settings.DEBUG:
        return AGENT_MODELS
    return [model for model in AGENT_MODELS if model is not TestAgent]


def agent_list(request):
    agents = [
        {
            "id": obj_id,
            "table_name": model._meta.model_name,
            "name": obj_name,
            "valid": status_icon(obj_valid),
            "provider": model._meta.verbose_name,
            "capabilities": get_agent_capabilities(model),
        }
        for model in _agent_models()
        for obj_id, obj_name, obj_valid in model.objects.order_by("name").values_list(
            "id", "name", "valid"
        )
    ]
    context = {
        **core_admin_site.each_context(request),
        "title": _("Agents"),
        "agents": agents,
    }
    return render(request, "admin/agent.html", context)


def agent_add(request):
    if request.method == "POST":
        agent_name = request.POST.get("agent_name", "")
        allowed_models = {model._meta.model_name for model in _agent_models()}
        if agent_name in allowed_models:
            return redirect(f"/core/{agent_name}/add")
        return redirect("/")
    agent_choices = [
        {
            "table_name": model._meta.model_name,
            "provider": model._meta.verbose_name,
            "capabilities": get_agent_capabilities(model),
        }
        for model in _agent_models()
    ]
    context = {
        **core_admin_site.each_context(request),
        "title": _("Add Agent"),
        "agent_choices": agent_choices,
    }
    return render(request, "admin/agent_add.html", context)


core_admin_site = CoreAdminSite()

if settings.USER_MANAGEMENT:
    core_admin_site.register(User, UserAdmin)
    core_admin_site.register(Group, GroupAdmin)
