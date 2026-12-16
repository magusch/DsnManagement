from copy import copy

from .helper.open_ai_helper import apply_manual_transfer, parse_breakdown, editorial_adjustment, pin_manual_schedule, manual_schedule_fits
from django.contrib import admin, messages
from django.contrib.admin.views.main import ChangeList
from django.core import signing
from django.core.exceptions import PermissionDenied
from django.http import HttpResponseBadRequest, HttpResponseRedirect, JsonResponse
from django.views.decorators.http import require_http_methods
from city.models import City
from django.utils.translation import ngettext
from django.utils.html import format_html
from django.utils.http import urlencode
from django.utils import timezone
from django.db.models import Case, Count, Exists, F, IntegerField, OuterRef, Q, Value, When
from django.db.models.signals import post_save, post_delete


from .models import (
    Event, EventListView, EventReadBaseline, Events2Post, EventsNotApprovedNew,
    EventsNotApprovedProposed, Parameter, PostingTime, Status, status_color,
)


SUMMARY_CACHE_KEY = 'events2post:summary:{city}'
CATEGORY_SUMMARY_CACHE_KEY = 'events2post:category_summary:{scope}:{city}'
CATEGORY_SUMMARY_SCOPES = ('upcoming', 'past', 'all', 'default')


def invalidate_events2post_summary(**kwargs):
    from django.core.cache import cache
    from city.models import get_cities

    cities = list(get_cities())  # includes 'all'
    cache.delete_many([SUMMARY_CACHE_KEY.format(city=c) for c in cities] +
                      [CATEGORY_SUMMARY_CACHE_KEY.format(scope=s, city=c)
                       for s in CATEGORY_SUMMARY_SCOPES for c in cities])


EVENT_MODELS = {model._meta.model_name: model for model in (
    EventsNotApprovedNew, EventsNotApprovedProposed, Events2Post, Event,
)}
PAGE_SALT = "events.admin.changelist"


def unread_condition(user, model_name):
    baseline = EventReadBaseline.objects.filter(model_name=model_name).values("last_existing_pk")
    seen = EventListView.objects.filter(user=user, model_name=model_name, event_pk=OuterRef("pk"))
    return Q(pk__gt=baseline[:1]) & ~Exists(seen)


class EventReadChangeList(ChangeList):
    def get_results(self, request):
        super().get_results(request)
        self.result_list = self.result_list.annotate(
            unread_for_user=unread_condition(request.user, self.model._meta.model_name)
        )


class EventReadAdminMixin:
    def get_changelist(self, request, **kwargs):
        return EventReadChangeList

    def changelist_view(self, request, extra_context=None):
        response = super().changelist_view(request, extra_context)
        context = getattr(response, "context_data", None)
        if context and "cl" in context:
            ids = [row.pk for row in context["cl"].result_list if row.unread_for_user]
            if ids:
                context["event_read_page"] = signing.dumps(
                    [request.user.pk, self.model._meta.model_name, ids], salt=PAGE_SALT, compress=True
                )
        return response


class EventFacetCountsMixin:
    def choices(self, changelist):
        if not changelist.add_facets:
            yield from super().choices(changelist)
            return

        qs = changelist.get_queryset(self.request, exclude_parameters=self.expected_parameters())
        unread = unread_condition(self.request.user, qs.model._meta.model_name)
        page_ids = [row.pk for row in changelist.result_list]
        rows = qs.order_by().values(facet_group=self.group_expression()).annotate(
            total=Count("pk"), unread=Count("pk", filter=unread),
            remaining=Count("pk", filter=unread & ~Q(pk__in=page_ids)),
        )
        counts = {row["facet_group"]: row for row in rows}
        plain = copy(changelist)
        plain.add_facets = False
        choices = iter(super().choices(plain))
        yield next(choices)
        for (value, _), choice in zip(self.group_choices(), choices):
            row = counts.get(value, {})
            before = row.get("unread", 0)
            after = row.get("remaining", 0)
            choice["display"] = format_html(
                '{} — {}<span title="Непросмотренные" data-unread-remaining="{}">{}</span>',
                choice["display"], row.get("total", 0), after, f" ({before})" if before else "",
            )
            yield choice


class EventStatusFilter(EventFacetCountsMixin, admin.ChoicesFieldListFilter):
    def group_expression(self):
        return F("status")

    def group_choices(self):
        return self.field.flatchoices


@require_http_methods(["GET", "POST"])
def event_read_counts(request):
    allowed = {
        name: model for name, model in EVENT_MODELS.items()
        if admin.site.get_model_admin(model).has_view_or_change_permission(request)
    }
    if request.method == "POST":
        try:
            user_id, name, ids = signing.loads(request.POST.get("page", ""), salt=PAGE_SALT)
        except signing.BadSignature:
            return HttpResponseBadRequest()
        if user_id != request.user.pk or name not in allowed:
            raise PermissionDenied
        unread_ids = allowed[name].objects.filter(
            unread_condition(request.user, name), pk__in=ids
        ).values_list("pk", flat=True)
        EventListView.objects.bulk_create(
            [EventListView(user=request.user, model_name=name, event_pk=pk) for pk in unread_ids],
            ignore_conflicts=True,
        )

    counts = []
    for name, model in allowed.items():
        qs = model.objects.filter(unread_condition(request.user, name))
        if model is not Event and request.city != City.ALL:
            qs = qs.filter(city_id=request.city)
        counts.append(qs.order_by().values(label=Value(name)).annotate(total=Count("pk")).values_list("label", "total"))
    return JsonResponse(dict(counts[0].union(*counts[1:], all=True)) if counts else {})


class Events2PostChangeList(EventReadChangeList):
    """Treat the custom 'show' query param as a non-filter param so it
    survives pagination links but doesn't trigger IncorrectLookupParameters."""

    def get_filters_params(self, params=None):
        lookup_params = super().get_filters_params(params)
        lookup_params.pop('show', None)
        return lookup_params



post_save.connect(invalidate_events2post_summary, sender=Events2Post, dispatch_uid='events2post_summary_save')
post_delete.connect(invalidate_events2post_summary, sender=Events2Post, dispatch_uid='events2post_summary_delete')


from . import utils
from django import forms
from city.admin_mixins import CityScopedAdmin
from .widgets import PlaceAutocompleteWidget
from .helper.colors import css_color


def open_url(obj):
    return format_html("<a href='{}' target='_blank'>{}</a>", obj.url, obj.url)


open_url.short_description = "URL"



def _locked_event_rows(queryset):
    """Lock event rows without inherited nullable admin joins."""
    return queryset.select_related(None).select_for_update(of=('self',))


class FromDateFilter(admin.SimpleListFilter):
    title = 'Event Date Filter'
    parameter_name = 'from_date_field'

    def lookups(self, request, model_admin):
        return [
            ('date_from_tomorrow', 'Tomorrow'),
            ('date_from_tmrw_until_end', 'Tomorrow – End Week'),
            ('date_from_3days', '3 days ahead'),
            ('date_from_week', 'A week ahead'),
            ('date_from_next_week', 'Next week (Mon-Sun)'),
        ]

    def queryset(self, request, queryset):
        if self.value() == 'date_from_tomorrow':
            return queryset.filter(from_date__gte=(timezone.now() + timezone.timedelta(days=1)))
        if self.value() == 'date_from_tmrw_until_end':
            monday = timezone.now() + timezone.timedelta(days=(7 - timezone.now().weekday()))
            return queryset.filter(from_date__gte=(timezone.now() + timezone.timedelta(days=1))).filter(from_date__lt=monday)
        if self.value() == 'date_from_3days':
            return queryset.filter(from_date__gte=(timezone.now() + timezone.timedelta(days=3)))
        if self.value() == 'date_from_week':
            return queryset.filter(from_date__gte=(timezone.now() + timezone.timedelta(days=7)))
        if self.value() == 'date_from_next_week':
            monday = timezone.now() + timezone.timedelta(days=(7 - timezone.now().weekday()))
            sunday = monday + timezone.timedelta(days=6)
            return queryset.filter(from_date__gte=monday).filter(from_date__lt=sunday)
        return queryset


class SourceFilter(EventFacetCountsMixin, admin.SimpleListFilter):
    title = 'Source Filter'
    parameter_name = 'source_field'

    SOURCES = {
        'timepad': ('Timepad', 'TIMEPAD-'),
        'ticketscloud': ('Ticketscloud', 'TC-'),
        'radario': ('Radario', 'RADARIO-'),
        'mts': ('MTS', 'MTS-'),
        'qtickets': ('Qtickets', 'QT-'),
        'vk': ('VK', 'VK-'),
        'culture': ('Culture', 'CLTR-'),
        'kassir': ('Kassir', 'KASSIR-'),
        'cfg': ('Cfg', 'CFG-'),
        'afisha': ('Afisha', 'AFISHA-'),
        'yandex': ('Yandex', 'YA-'),
        'tripster': ('Tripster', 'TRIPSTER-'),
        'tg': ('Telegram', 'TG-'),
    }

    def lookups(self, request, model_admin):
        return [(key, label) for key, (label, _) in self.SOURCES.items()] + [('other', 'Other')]

    def group_choices(self):
        return self.lookup_choices

    def group_expression(self):
        return Case(
            *(When(event_id__startswith=prefix, then=Value(key))
              for key, (_, prefix) in self.SOURCES.items()),
            default=Value('other'),
        )

    def queryset(self, request, queryset):
        value = self.value()
        if value in self.SOURCES:
            return queryset.filter(event_id__startswith=self.SOURCES[value][1])
        if value == 'other':
            return queryset.alias(source_group=self.group_expression()).filter(source_group='other')
        return queryset


class EventsAdmin(EventReadAdminMixin, CityScopedAdmin, admin.ModelAdmin):
    change_list_template = "events/change_list_not_approved.html"

    list_display = ["title", "status_color_display", "from_date_order", open_url, "score"]
    list_filter = [("status", EventStatusFilter), FromDateFilter, SourceFilter, "explored_date"]
    search_fields = ["title", "post"]
    actions = ["approve_event", "moderate_events", "recalculate_scores", "mark_as_rejected", "mark_as_spam", "mark_as_duplicate"]
    ordering = ["-explored_date", "-from_date"]
    readonly_fields = ('image_tag',)

    def status_color_display(self, obj):
        return obj.status_color()
    status_color_display.short_description = "Status"
    status_color_display.admin_order_field = "status"

    # def get_queryset(self, request):
    #     qs = super().get_queryset(request)
    #     if 'object_id' in request.resolver_match.kwargs:
    #         return qs
    #     if any(k.startswith('status') for k in request.GET):
    #         return qs
    #     return qs #.exclude(status__in=['approved', 'rejected', 'spam', 'duplicate'])

    def approve_event(self, request, queryset):
        updated = queryset.update(approved=True)
        self._change_status(request, queryset, Status.APPROVED)
        utils.move_event_to_post(self.model)

    def from_date_order(self, obj):
        return obj.from_date_color()

    from_date_order.admin_order_field = 'from_date'

    def moderate_events(self, request, queryset):
        ids = list(queryset.values_list('id', flat=True))
        success, error = utils.moderate_not_approved_events(ids)
        if success:
            self.message_user(
                request,
                ngettext(
                    "%d event was successfully added for moderation AI process.",
                    "%d events were successfully added for moderation AI process.",
                    len(ids),
                )
                % len(ids),
                messages.SUCCESS,
            )
        else:
            self.message_user(
                request,
                f"API error: {error}",
                messages.ERROR,
            )

    def _change_status(self, request, queryset, status):
        updated = queryset.update(status=status)
        label = status.label
        self.message_user(
            request,
            ngettext(
                f"%d event was marked as {label}.",
                f"%d events were marked as {label}.",
                updated,
            ) % updated,
            messages.SUCCESS,
        )

    def mark_as_rejected(self, request, queryset):
        self._change_status(request, queryset, Status.REJECTED)
    mark_as_rejected.short_description = "Mark as Rejected"

    def mark_as_spam(self, request, queryset):
        self._change_status(request, queryset, Status.SPAM)
    mark_as_spam.short_description = "Mark as Spam"

    def mark_as_duplicate(self, request, queryset):
        self._change_status(request, queryset, Status.DUPLICATE)
    mark_as_duplicate.short_description = "Mark as Duplicate"

    def recalculate_scores(self, request, queryset):
        ids = list(queryset.values_list('id', flat=True))
        table = self.model._meta.db_table
        success, error = utils.recalculate_scores(ids, table)
        if success:
            self.message_user(
                request,
                ngettext(
                    "%d event was successfully added for score recalculation.",
                    "%d events were successfully added for score recalculation.",
                    len(ids),
                )
                % len(ids),
                messages.SUCCESS,
            )
        else:
            self.message_user(
                request,
                f"API error: {error}",
                messages.ERROR,
            )
    recalculate_scores.short_description = "Recalculate scores"

    def image_tag(self, obj):
        if obj.image_upload:
            return format_html('<img src="{}" style="max-width: 200px; max-height: 200px;" />', obj.image_upload.url)
        return 'No Image'

    approve_event.short_description = "Mark selected stories as approved"


# Edited form
class Events2PostAdminForm(forms.ModelForm):
    class Meta:
        model = Events2Post
        widgets = {
            'address': PlaceAutocompleteWidget(),
        }
        fields = '__all__'


class Events2PostAdmin(EventReadAdminMixin, CityScopedAdmin, admin.ModelAdmin):
    change_list_template = "events/change_list_approved.html"
    change_form_template = "events/change_form.html"

    class Media:
        js = ('admin_place_searching.js',)

    list_display = [
        "title",
        "post_date",
        "from_date_color",
        "post_issues",
        open_url,
        "status_color",
        "queue",
        "main_category",
    ]

    list_editable = ["queue", "post_date", "main_category"]
    list_select_related = ("main_category", "place")
    search_fields = ["title", "post", "address"]
    actions = [
        "prepare_events",
        "update_post_text_for_posting",
        "change_queue",
        "change_status_to_ReadyToPost",
        "change_status_to_Spam",
        "change_status_to_OnlyApi",
        "allow_automatic_routing",
        "mark_as_duplicate",
        'transfer_events_to_site',
        'post_date_order_by_queue',
        'text_post_check',
        'upload_image_s3'
    ]
    admin.ModelAdmin.save_on_top = True
    admin.ModelAdmin.actions_on_bottom = True
    admin.ModelAdmin.actions_selection_counter = True

    readonly_fields = ("markdown_post_view_model",)
    exclude = ("queue", "explored_date", )

    exclude_posted = ("markdown_post_view_model", "image_upload",
                      "address", "place", "post_date", "is_ready")
    exclude_not_posted = ('post_url',)

    def get_fields(self, request, obj=None):
        fields = super().get_fields(request, obj)
        if obj and obj.status == 'Posted':
            for incl_field in self.exclude_not_posted:
                if incl_field not in fields:
                    fields.append(incl_field)
            fields = [field for field in fields if field not in self.exclude_posted]
        else:
            fields = [field for field in fields if field not in self.exclude_not_posted]

        return fields

    form = Events2PostAdminForm

    DEFAULT_HIDDEN_STATUSES = ['Posted', 'Spam', 'OnlyApi', 'Expired', 'Duplicate']
    UPCOMING_STATUSES = ['ReadyToPost', 'OnlyApi', 'Posted', 'Duplicate']

    def can_publish_now(self, request, event):
        return (
            self.selected_city(request) in (City.ALL, event.city_id)
            and event.city_id != City.ALL and event.status in ('ReadyToPost', 'Error')
            and not event.post_url and bool(event.post.strip())
        )

    def render_change_form(self, request, context, *args, **kwargs):
        event = context.get('original')
        context['can_publish_now'] = (
            request.method == 'GET' and event and self.has_change_permission(request, event)
            and self.can_publish_now(request, event)
        )
        return super().render_change_form(request, context, *args, **kwargs)

    def change_view(self, request, object_id, form_url='', extra_context=None):
        if request.method != 'POST' or '_publish_now' not in request.POST:
            return super().change_view(request, object_id, form_url, extra_context)

        event = self.get_object(request, object_id)
        if not event or not self.has_change_permission(request, event):
            raise PermissionDenied
        if request.POST.get('_publish_now') != event.city_id:
            return HttpResponseBadRequest('Check the event city before publishing.')
        if not self.can_publish_now(request, event):
            self.message_user(request, 'This post is unavailable for publishing.', messages.ERROR)
        else:
            response, error = utils.channel_api_request({
                'method': 'POST',
                'api_url': f'api/events/{event.pk}/publish-now',
                'params': {'city': event.city_id},
            })
            try:
                result = response.json() if response is not None and not error else {}
            except ValueError:
                result = {}
            if (isinstance(result, dict) and result.get('status') == 'success'
                    and result.get('event_id') == event.pk and result.get('city') == event.city_id
                    and result.get('message_id')):
                self.message_user(request, f"Published to Telegram ({event.city_id}): {result.get('post_url') or result['message_id']}")
            elif error and response is not None:
                self.message_user(request, f"Telegram publication error — {error}", messages.ERROR)
            else:
                self.message_user(request, "Publication unconfirmed. Check Telegram before retrying.", messages.ERROR)
            invalidate_events2post_summary()
        return HttpResponseRedirect(request.get_full_path())

    def get_changelist(self, request, **kwargs):
        return Events2PostChangeList

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        formfield = super().formfield_for_foreignkey(db_field, request, **kwargs)
        if db_field.name == "main_category":
            # Evaluate choices once: otherwise every list_editable row re-queries categories.
            formfield.choices = list(formfield.choices)
        return formfield

    def get_queryset(self, request):
        queryset = super().get_queryset(request)
        if 'object_id' in request.resolver_match.kwargs:
            return queryset
        show = request.GET.get('show')
        if show == 'upcoming':
            return queryset.filter(
                to_date__gte=timezone.now(),
                status__in=self.UPCOMING_STATUSES,
            )
        if show == 'past':
            return queryset.filter(to_date__lt=timezone.now())
        if request.GET.get('all') == 'true':
            return queryset
        return queryset.exclude(status__in=self.DEFAULT_HIDDEN_STATUSES)

    CATEGORY_PARAM = 'main_category__id__exact'

    show_full_result_count = False

    SUMMARY_CACHE_TTL = 120
    SUMMARY_STATUS_KEYS = ['ReadyToPost', 'ForFuture', 'Scrape', 'Error', 'Rejected',
                           'OnlyApi', 'Posted', 'Spam', 'Expired', 'Duplicate']

    def changelist_view(self, request, extra_context=None):
        if request.method == 'POST':
            invalidate_events2post_summary()
        extra_context = extra_context or {}
        extra_context['show_all_url'] = self._build_url(request, {'all': 'true'}, drop=['show'])
        extra_context['filter_ready_to_post_url'] = self._build_url(request, {'status__exact': 'ReadyToPost'})
        extra_context['show_upcoming_url'] = self._build_url(request, {'show': 'upcoming'}, drop=['all'])
        extra_context['show_past_url'] = self._build_url(request, {'show': 'past'}, drop=['all'])
        extra_context['status_summary'], extra_context['date_counts'] = self._get_summary(request)
        extra_context['category_summary'] = self._get_category_summary(request)
        extra_context['category_clear_url'] = self._build_url(request, {}, drop=[self.CATEGORY_PARAM])
        extra_context['active_category_id'] = request.GET.get(self.CATEGORY_PARAM, '')
        return super().changelist_view(request, extra_context=extra_context)

    def _build_url(self, request, params, drop=None):
        from django.urls import reverse

        opts = self.model._meta
        base_url = reverse(f'admin:{opts.app_label}_{opts.model_name}_changelist')
        query_params = request.GET.copy()
        for key in (drop or []):
            query_params.pop(key, None)
        for key, value in params.items():
            query_params[key] = value
        query_string = urlencode(query_params, doseq=True)
        return f'{base_url}?{query_string}' if query_string else base_url

    def _get_summary(self, request):
        """Status counters and upcoming/past/all counters in one query."""
        from django.db.models import Count
        from django.core.cache import cache

        cache_key = SUMMARY_CACHE_KEY.format(city=self.selected_city(request))
        cached = cache.get(cache_key)
        if cached is not None:
            return cached

        now = timezone.now()
        row = self.scope_by_city(request, Events2Post.objects.all()).aggregate(
            **{f'status_{key}': Count('id', filter=Q(status=key)) for key in self.SUMMARY_STATUS_KEYS},
            # upcoming должен совпадать с тем, что показывает get_queryset(show=upcoming)
            upcoming=Count('id', filter=Q(to_date__gte=now, status__in=self.UPCOMING_STATUSES)),
            past=Count('id', filter=Q(to_date__lt=now)),
            all=Count('id'),
        )
        status_summary = [(key, row[f'status_{key}'], css_color(status_color.get(key, 'gray')))
                          for key in self.SUMMARY_STATUS_KEYS if row[f'status_{key}'] > 0]
        date_counts = {key: row[key] for key in ('upcoming', 'past', 'all')}
        result = (status_summary, date_counts)
        cache.set(cache_key, result, self.SUMMARY_CACHE_TTL)
        return result

    def _base_queryset_for_date_filter(self, request):
        """Mirror get_queryset's date/visibility logic but ignore category — used
        for sidebar counters so they reflect the active date scope."""
        qs = self.scope_by_city(request, Events2Post.objects.all())
        show = request.GET.get('show')
        if show == 'upcoming':
            return qs.filter(to_date__gte=timezone.now(), status__in=self.UPCOMING_STATUSES)
        if show == 'past':
            return qs.filter(to_date__lt=timezone.now())
        if request.GET.get('all') == 'true':
            return qs
        return qs.exclude(status__in=self.DEFAULT_HIDDEN_STATUSES)

    def _get_category_summary(self, request):
        from django.db.models import Count
        from django.core.cache import cache

        # Scope зависит от show/all — включаем его в ключ, чтобы не смешивать срезы.
        show = request.GET.get('show')
        if show in ('upcoming', 'past'):
            scope = show
        else:
            scope = 'all' if request.GET.get('all') == 'true' else 'default'
        cache_key = CATEGORY_SUMMARY_CACHE_KEY.format(scope=scope, city=self.selected_city(request))

        counts = cache.get(cache_key)
        if counts is None:
            rows = (self._base_queryset_for_date_filter(request)
                    .filter(main_category__isnull=False)
                    .values('main_category_id', 'main_category__name')
                    .annotate(n=Count('id'))
                    .order_by('-n'))
            counts = [(str(row['main_category_id']), row['main_category__name'], row['n'])
                      for row in rows if row['n']]
            cache.set(cache_key, counts, self.SUMMARY_CACHE_TTL)

        # URL строится из текущего request.GET — вне кэша, иначе утекут чужие параметры.
        return [{
            'id': cat_id,
            'name': name,
            'count': count,
            'url': self._build_url(request, {self.CATEGORY_PARAM: cat_id}),
        } for cat_id, name, count in counts]

    def markdown_post_view(self, instance):
        return instance.markdown_post_view_model()

    def post_issues(self, obj):
        return obj.post_check_html()
    post_issues.short_description = 'Issues'

    def get_ordering(self, request):
        status_order = Case(
            When(status='Error', then=Value(0)),
            When(status='Posted', then=Value(1)),
            When(status='ReadyToPost', then=Value(2)),
            When(status='Scrape', then=Value(3)),
            When(status='ForFuture', then=Value(4)),
            When(status='OnlyApi', then=Value(5)),
            When(status='Rejected', then=Value(6)),
            When(status='Expired', then=Value(7)),
            When(status='Spam', then=Value(8)),
            When(status='Duplicate', then=Value(9)),
            default=Value(10),
            output_field=IntegerField(),
        )
        return [status_order, "queue"]


    def _manual_transfer(self, queryset, target):
        from django.db import transaction
        with transaction.atomic():
            rows = list(_locked_event_rows(queryset).only('id', 'status', 'score', 'score_breakdown', 'post_date'))
            for event in rows:
                apply_manual_transfer(event, target)
            queryset.model.objects.bulk_update(rows, ['status', 'score', 'score_breakdown', 'post_date'])
        return len(rows)

    @admin.action(description="Разрешить автоматический выбор канала/API")
    def allow_automatic_routing(self, request, queryset):
        from django.db import transaction
        with transaction.atomic():
            rows = list(_locked_event_rows(queryset).only('id', 'score_breakdown', 'score'))
            for event in rows:
                bd = dict(parse_breakdown(event.score_breakdown) or {})
                old_adjustment = bd.get('rating_adjustment', 0)
                bd.pop('manual_transfer', None)
                bd.pop('manual_schedule', None)
                manual = dict(bd.get('manual') or {})
                manual.pop('target', None)
                bd['manual'] = manual
                bd['routing'] = {'reason': 'low_priority'}
                adjustment = editorial_adjustment(bd)
                if event.score is not None:
                    bd['base_total'] = bd.get('base_total', event.score - old_adjustment)
                    event.score = max(0, min(100, bd['base_total'] + adjustment))
                    bd['total'] = event.score
                bd['rating_adjustment'] = adjustment
                event.score_breakdown = bd
            queryset.model.objects.bulk_update(rows, ['score_breakdown', 'score'])
        self.message_user(request, f"Автовыбор разрешён для {len(rows)} событий.")

    def save_model(self, request, obj, form, change):
        if change and 'status' in form.changed_data and obj.status in ('ReadyToPost', 'OnlyApi'):
            apply_manual_transfer(obj, obj.status)
        elif 'score_breakdown' in form.changed_data:
            bd = dict(parse_breakdown(obj.score_breakdown) or {})
            previous = parse_breakdown(Events2Post.objects.filter(pk=obj.pk).values_list('score_breakdown', flat=True).first()) or {} if change else {}
            adjustment = editorial_adjustment(bd)
            if obj.score is not None:
                bd['base_total'] = bd.get('base_total', obj.score - previous.get('rating_adjustment', 0))
                obj.score = max(0, min(100, bd['base_total'] + adjustment))
                bd['total'] = obj.score
            bd['rating_adjustment'] = adjustment
            obj.score_breakdown = bd
        if change and obj.status == 'ReadyToPost' and {'queue', 'post_date'} & set(form.changed_data):
            if 'queue' in form.changed_data and 'post_date' not in form.changed_data:
                slots = request.__dict__.get('_dsn_queue_slots')
                if slots is None:
                    slots = dict(Events2Post.objects.filter(city_id=obj.city_id, status='ReadyToPost')
                                 .values_list('queue', 'post_date'))
                    request._dsn_queue_slots = slots
                obj.post_date = slots.get(obj.queue, obj.post_date)
            pin_manual_schedule(obj)
        super().save_model(request, obj, form, change)

    def change_status_to_ReadyToPost(self, request, queryset):
        updated = self._manual_transfer(queryset, "ReadyToPost")
        self.message_user(
            request,
            ngettext(
                "%d event was changed on ReadyToPost.",
                "%d events were changed on ReadyToPost.",
                updated,
            )
            % updated,
            messages.SUCCESS,
        )

    def change_status_to_Spam(self, request, queryset):
        updated = queryset.update(status="Spam")
        self.message_user(
            request,
            ngettext(
                "%d event was changed on Spam.",
                "%d events were changed on Spam.",
                updated,
            )
            % updated,
            messages.SUCCESS,
        )

    def change_status_to_OnlyApi(self, request, queryset):
        updated = self._manual_transfer(queryset, "OnlyApi")
        self.message_user(
            request,
            ngettext(
                "%d event was changed on OnlyApi.",
                "%d events were changed on OnlyApi.",
                updated,
            )
            % updated,
            messages.SUCCESS,
        )

    def mark_as_duplicate(self, request, queryset):
        updated = queryset.update(status="Duplicate")
        self.message_user(
            request,
            ngettext(
                "%d event was marked as Duplicate.",
                "%d events were marked as Duplicate.",
                updated,
            )
            % updated,
            messages.SUCCESS,
        )
    mark_as_duplicate.short_description = "Mark as Duplicate"

    def post_date_order_by_queue(self, request, queryset):
        city = self.collection_city(request)
        if city:
            try:
                utils.post_date_order_by_queue(city=city)
            except ValueError as error:
                self.message_user(request, str(error), messages.ERROR)
    post_date_order_by_queue.short_description = "Post date order by queue"
    post_date_order_by_queue.acts_on_all = True


    # Rotate explicit placements from an immutable snapshot.
    def change_queue(self, request, queryset):
        from django.db import transaction
        city = self.collection_city(request)
        if city is None:
            return
        with transaction.atomic():
            rows = list(_locked_event_rows(queryset.filter(city_id=city)).order_by('queue', 'pk'))
            if len(rows) < 2 or any(e.status != 'ReadyToPost' for e in rows):
                self.message_user(request, 'Выбери минимум два события ReadyToPost.', messages.WARNING)
                return
            placements = [(e.queue, e.post_date) for e in rows]
            if any(not manual_schedule_fits(e, placements[(i + 1) % len(rows)][1]) for i, e in enumerate(rows)):
                self.message_user(request, 'Перестановка невозможна: дата публикации вне срока мероприятия.', messages.ERROR)
                return
            for index, event in enumerate(rows):
                event.queue, event.post_date = placements[(index + 1) % len(rows)]
                pin_manual_schedule(event)
            queryset.model.objects.bulk_update(rows, ['queue', 'post_date', 'score_breakdown'])
        self.message_user(request, f'Позиции {len(rows)} событий переставлены и закреплены.', messages.SUCCESS)

    change_queue.short_description = "Change event place"

    def update_post_text_for_posting(self, request, queryset):
        api_ok = 0
        fallback_ok = 0
        errors = []

        for event in queryset:
            response, error = utils.channel_api_request({
                "api_url": f"api/events/remake_post/{event.id}?save=true",
                "method": "POST",
                "data": {},
            })
            if not error:
                api_ok += 1
            else:
                try:
                    event.remake_post(save=True)
                    fallback_ok += 1
                except Exception as e:
                    errors.append(f"{event.id}: {e}")

        parts = []
        if api_ok:
            parts.append(f"{api_ok} через API")
        if fallback_ok:
            parts.append(f"{fallback_ok} локально")
        if errors:
            parts.append(f"ошибки: {'; '.join(errors)}")

        self.message_user(request, "Посты обновлены: " + ", ".join(parts),
                          messages.WARNING if errors else messages.SUCCESS)

    update_post_text_for_posting.short_description = "Обновить текст поста"


    def transfer_events_to_site(self, request, queryset):
        updated = utils.move_event_to_site(self.model)
        self.message_user(
            request,
            ngettext(
                "%d event was successfully transfered to site version.",
                "%d events were successfully transfered to site version.",
                updated,
            )
            % updated,
            messages.SUCCESS,
        )

    def text_post_check(self, request, queryset):
        text = '%d events with issues:'
        updated = 0
        for obj in queryset:
            check_result = obj.post_check()
            if check_result:
                text += f" {obj.title} – {check_result};"
                updated += 1

        self.message_user(
            request,
            ngettext(
                text,
                text,
                updated
            )
            % updated,
        )


    def prepare_events(self, request, queryset):
        ids = list(queryset.values_list('id', flat=True))
        success, error = utils.prepare_events(ids)
        if success:
            self.message_user(
                request,
                ngettext(
                    "%d event was successfully added for preparing to post.",
                    "%d events were successfully added for preparing to post.",
                    len(ids),
                )
                % len(ids),
                messages.SUCCESS,
            )
        else:
            self.message_user(
                request,
                f"API error: {error}",
                messages.ERROR,
            )

    def upload_image_s3(self, request, queryset):
        ids = list(queryset.values_list('id', flat=True))
        success, error = utils.upload_image_event_to_s3(ids)
        if success:
            self.message_user(
                request,
                ngettext(
                    '%d event was successfully added for uploading images to s3.',
                    '%d events were successfully added for uploading images to s3.',
                    len(ids),
                )
                % len(ids),
                messages.SUCCESS,
            )
        else:
            self.message_user(
                request,
                f"API error: {error}",
                messages.ERROR,
            )


weekdays = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]


class PostingTimesAdmin(CityScopedAdmin, admin.ModelAdmin):

    list_filter = ["kind", "start_weekday"]
    ordering = ["start_weekday", "posting_time"]
    list_editable = ["posting_time", "kind"]

    def weekdays(self):
        if (0 <= self.start_weekday < 7) & (0 <= self.end_weekday < 7):
            return f"{weekdays[self.start_weekday]}-{weekdays[self.end_weekday]}"
        if self.start_weekday < 0:  # we can add special postingtime for special date
            return f"day – {self.start_weekday*-1}"

    list_display = ["id", weekdays, "posting_time", "kind"]


class ParametersAdmin(CityScopedAdmin, admin.ModelAdmin):
    city_shared = True
    list_display = ['site', 'parameter_name', 'value', 'commentary']
    list_editable = ['value', 'commentary']
    actions = ["copy",]
    change_list_template = "events/param_change_list.html"

    def copy(self, request, queryset):
        for obj in queryset:
            obj.id = None
            obj.save()
    copy.short_description = "Duplicate selected record"


admin.site.register(EventsNotApprovedNew, EventsAdmin)
admin.site.register(EventsNotApprovedProposed, EventsAdmin)
admin.site.register(PostingTime, PostingTimesAdmin)
admin.site.register(Events2Post, Events2PostAdmin)
admin.site.register(Parameter, ParametersAdmin)

@admin.register(Event)
class ArchivedEventAdmin(EventReadAdminMixin, admin.ModelAdmin):
    pass
