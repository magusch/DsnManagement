import json
from urllib.parse import unquote, urlsplit

import markdown

from django.utils import formats, timezone
from django.http import HttpResponse, JsonResponse
from django.contrib.admin.views.decorators import staff_member_required
from django.shortcuts import redirect, get_object_or_404
from django.contrib.auth.decorators import permission_required
from django.core.exceptions import ValidationError
from django.core.validators import URLValidator
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST
from django.views.decorators.csrf import csrf_exempt
from django.template import loader
from django.contrib import messages

from city.context import city_context, city_from_request
from city.models import City

from .models import EventsNotApprovedNew, EventsNotApprovedProposed, Events2Post, Parameter, Event, PostingTime

from . import utils

from .helper.load_parameters import merge_city_parameters
from .helper.open_ai_helper import OpenAIHelper
import threading
from django.db import close_old_connections
from types import SimpleNamespace


def _run_in_background(target, *args, city=None, **kwargs):
    # The thread doesn't inherit the request's timezone override — enter the city again.
    def _wrapper():
        try:
            close_old_connections()
            with city_context(city):
                target(*args, **kwargs)
        finally:
            close_old_connections()
    threading.Thread(target=_wrapper, daemon=True).start()


def event_post_html(request, event_id):
    event = get_object_or_404(Events2Post, pk=event_id)
    # image = f"<img src='{event.image}'>"
    # html = image + markdown.markdown(event.post)
    return HttpResponse(event.markdown_post_view_model())


def all_events(request):
    all_events = Events2Post.objects.filter(status="Posted")
    template = loader.get_template('index.html')
    context = {
        'all_events': all_events,
    }
    return HttpResponse(template.render(context, request))


def event_list(request):
    events = Event.objects.all()
    template = loader.get_template('events/event_list.html')
    context = {
        'events': events
    }
    return HttpResponse(template.render(context, request))


def event_full(request, id):
    event = get_object_or_404(Event, pk=id)
    template = loader.get_template('events/event_full.html')
    context = {
        'event': event
    }
    return HttpResponse(template.render(context, request))


@staff_member_required
def check_event_status(request):
    return HttpResponse("Pass")

@staff_member_required
def count_events_by_day(request):
    answer = json.dumps(utils.count_events_by_day(city_from_request(request)))
    return HttpResponse(answer)

@staff_member_required
def move_approved_events(request):
    city = city_from_request(request)

    def _do_move():
        utils.move_event_to_post(EventsNotApprovedNew, city)
        utils.move_event_to_post(EventsNotApprovedProposed, city)
    _run_in_background(_do_move, city=city)
    if 'HTTP_REFERER' in request.META:
        response = redirect(request.META['HTTP_REFERER'])
    else:
        response = HttpResponse('Ok')

    return response

@staff_member_required
def transfer_posted_events_to_site(request):
    _run_in_background(utils.move_event_to_site, Events2Post)
    if 'HTTP_REFERER' in request.META:
        response = redirect(request.META['HTTP_REFERER'])
    else:
        response = HttpResponse('Ok')

    return response


@staff_member_required
def remove_old_events(request):
    city = city_from_request(request)

    def _do_delete():
        utils.delete_old_events(EventsNotApprovedNew, city)
        utils.delete_old_events(EventsNotApprovedProposed, city)
        utils.delete_old_events(Events2Post, city)
    _run_in_background(_do_delete, city=city)
    if 'HTTP_REFERER' in request.META:
        response = redirect(request.META['HTTP_REFERER'])
    else:
        response = HttpResponse('Ok')
    return response


def _refresh_event_posting_time(ids, city, body=""):
    req = SimpleNamespace(body=body)
    qs = Events2Post.objects.filter(id__in=ids, city_id=city).order_by("queue")
    return utils.refresh_posting_time(None, req, queryset=qs, city=city)


def _fill_posting_time(kind, city, body=""):
    """Returns [(pk, aware datetime)] of the rows that got a new time."""
    if kind == PostingTime.KIND_DIGEST:
        from content_generator.utils import refresh_digest_posting_time

        return [(s.pk, s.scheduled_time) for s in refresh_digest_posting_time(city)]

    event_ids = list(
        Events2Post.objects.filter(status="ReadyToPost", city_id=city)
        .order_by("queue")
        .values_list("id", flat=True)
    )
    return [(e.pk, e.post_date) for e in _refresh_event_posting_time(event_ids, city, body)]


@csrf_exempt
@staff_member_required
def fill_empty_post_time(request):
    """Lay out the queue over PostingTime slots.

    ?kind=event (default) — Events2Post.post_date over `event` slots;
    ?kind=digest — content_generator PostingSchedule over `digest` slots.
    """
    kind = request.GET.get("kind") or request.POST.get("kind") or PostingTime.KIND_EVENT
    if kind not in (PostingTime.KIND_EVENT, PostingTime.KIND_DIGEST):
        return JsonResponse({"error": f"Unknown kind: {kind}"}, status=400)

    body_str = request.body.decode("utf-8", errors="ignore") if request.method == "GET" else ""
    city = city_from_request(request)

    if request.headers.get("x-requested-with") == "XMLHttpRequest":
        updated = _fill_posting_time(kind, city, body_str)
        return JsonResponse({
            "kind": kind,
            "count": len(updated),
            "updated": [
                {
                    "id": pk,
                    # exactly what the admin split-datetime inputs render
                    "date": formats.localize_input(timezone.localtime(dt).date()),
                    "time": formats.localize_input(timezone.localtime(dt).time()),
                }
                for pk, dt in updated
            ],
        })

    _run_in_background(_fill_posting_time, kind, city, body_str, city=city)

    if 'HTTP_REFERER' in request.META:
        return redirect(request.META['HTTP_REFERER'])
    return HttpResponse('Ok')


@staff_member_required
def update_all(request):
    city = city_from_request(request)

    def _do_update_all():
        try:
            utils.move_event_to_post(EventsNotApprovedNew, city)
            utils.move_event_to_post(EventsNotApprovedProposed, city)

            ids = list(
                Events2Post.objects.filter(status="ReadyToPost", city_id=city)
                .order_by("queue")
                .values_list("id", flat=True)
            )
            _refresh_event_posting_time(ids, city)

            utils.delete_old_events(EventsNotApprovedNew, city)
            utils.delete_old_events(EventsNotApprovedProposed, city)
            utils.delete_old_events(Events2Post, city)
            utils.move_event_to_site(Events2Post)
        finally:
            pass

    _run_in_background(_do_update_all, city=city)

    if 'HTTP_REFERER' in request.META:
        response = redirect(request.META['HTTP_REFERER'])
    else:
        response = HttpResponse('Ok')

    return response


@csrf_exempt
@staff_member_required
def get_parameters(request):
    if request.method == "GET":
        city = city_from_request(request)
        prms = Parameter.objects.filter(city_id__in=[city, City.ALL])

        if 'site' in request.GET:
            prms = prms.filter(site=request.GET['site'])

        if 'name' in request.GET:
            prms = prms.filter(parameter_name=request.GET['name'])

        params_in_db = merge_city_parameters(list(prms.values()), city)
        return HttpResponse(json.dumps(params_in_db))

# From post text to html
@staff_member_required
def markdown_to_html(request):
    html = ''
    if request.method == "POST":
        if 'text' in request.POST:
            html = markdown.markdown(request.POST['text'])
    if request.method == "GET":
        if 'text' in request.GET:
            html = markdown.markdown(request.GET['text'])
    return HttpResponse(html)

@csrf_exempt
@staff_member_required
def remake_post(request, id=0, save=0):
    if request.method == "POST":
        event_dict = dict(request.POST)

        for k, v in event_dict.items():
            event_dict[k] = v[0]
        new_event = utils.make_a_post_text(event_dict, save)
        return HttpResponse(json.dumps(new_event))

    if request.method == "GET" and id != 0:
        if type(id) != int:
            ids = id.split(',')
            new_posts = []
            for id_ex in ids:
                event = get_object_or_404(Events2Post, pk=id_ex)
                new_event = utils.make_a_post_text(event, save)
                new_posts.append(new_event['post'])

            return HttpResponse(json.dumps(new_posts))
        else:
            event = get_object_or_404(Events2Post, pk=id)
            new_event = utils.make_a_post_text(event, save)
            new_post = new_event['post']
            return HttpResponse(json.dumps(new_post))

    return redirect(request.META['HTTP_REFERER'])

@csrf_exempt
@staff_member_required
def remake_post_ai(request, id=0, save=0):
    if request.method == "POST":
        event_dict = dict(request.POST)

        for k, v in event_dict.items():
            event_dict[k] = v[0]

        city = event_dict.get('city_id') or event_dict.get('city') or city_from_request(request)
        new_event_data = OpenAIHelper(city).new_event_data(event_dict)
        return HttpResponse(json.dumps([new_event_data]))

    if request.method == "GET" and id != 0:
        # if type(id) != int:
        #     ids = id.split(',')
        #     new_posts = []
        #     for id_ex in ids:
        #         event = get_object_or_404(Events2Post, pk=id_ex)
        #         new_posts.append(utils.make_a_post_text(event, save))
        #
        #     return HttpResponse(json.dumps(new_posts))
        # else:
        # new_post = utils.make_a_post_text(event, save)
        event = get_object_or_404(Events2Post, pk=id)

        new_event_data = OpenAIHelper(event.city_id).new_event_data(event.__dict__)

        return HttpResponse(json.dumps([new_event_data]))

    return redirect(request.META['HTTP_REFERER'])


@staff_member_required
def check_posts(request):
    ready_to_post_events = (Events2Post.objects
                            .filter(status="ReadyToPost", city_id=city_from_request(request))
                            .order_by("queue"))
    result = []

    for event in ready_to_post_events:
        check_result = event.post_check()
        if check_result:
            result.append(
                {
                    'id': event.id,
                    'event_id': event.event_id,
                    'title': event.title,
                    'errors': event.post_check(),
                    'date_post': event.post_date.isoformat() if event.post_date else None
                }
            )

    answer = json.dumps(result, ensure_ascii=False)
    return HttpResponse(answer)


def _review_import_api(data):
    response, error = utils.channel_api_request(data)
    if error:
        if response is not None and response.status_code == 429:
            return None, 'Request limit reached.'
        return None, f'ChannelBot error: {error}'
    try:
        body = response.json()
    except ValueError:
        body = None
    if not isinstance(body, dict):
        return None, 'ChannelBot returned an invalid response.'
    return body, None


def _review_import_error(message, status=400):
    return JsonResponse({'error': message}, status=status)


@staff_member_required
@permission_required('events.add_eventsnotapprovednew', raise_exception=True)
@require_POST
def review_import(request):
    city = request.city
    if city == City.ALL or request.POST.get('city') != city:
        return _review_import_error('Select a city in the admin and reload this page.')
    url = request.POST.get('url', '').strip()
    content = request.POST.get('content', '')
    if url:
        try:
            URLValidator(schemes=['http', 'https'])(url)
        except ValidationError:
            return _review_import_error('Enter a full event URL starting with http:// or https://.')
        endpoint = 'event-from-url'
        payload = {'url': url}
    elif content.strip():
        endpoint = 'extract-events-from-text'
        payload = {'content': content, 'source': 'django'}
    else:
        return _review_import_error('Enter an event URL or paste the announcement text.')

    body, error = _review_import_api({'method': 'POST', 'api_url': f'api/ai/{endpoint}/',
                        'params': {'city': city}, 'data': payload})
    if error or not body.get('task_id'):
        return _review_import_error(error or 'ChannelBot did not return a task ID.', 502)
    return JsonResponse({'task_id': body['task_id']})


@staff_member_required
@permission_required('events.add_eventsnotapprovednew', raise_exception=True)
@require_GET
@never_cache
def review_import_status(request, task_id):
    if request.city == City.ALL or request.GET.get('city') != request.city:
        return _review_import_error('Select the city where you started the import to resume status checks.')
    body, error = _review_import_api({'method': 'GET', 'api_url': f'api/tasks/status/{task_id}',
                        'params': {'city': request.city, 'wait': 10}})
    if error:
        return _review_import_error(error, 502)
    return JsonResponse(body)


def add_city_to_proxy_request(data, request):
    """Put the city into a body forwarded to the bot, unless the body has one.

    Admin JS may name the city (an edit form sends its row's city — in the
    "all cities" mode the switcher has none); otherwise the switcher's city.
    """
    city = data.pop('city', None) or (request.city if request.city != City.ALL else None)
    payload = data.get('data')
    if city and data.get('method', 'GET').upper() in ('POST', 'PUT', 'PATCH') and isinstance(payload, dict):
        payload.setdefault('city', city)
    return data


@csrf_exempt
@staff_member_required
def proxy_request_to_channel_api(request):
    if request.method == "POST":

        data = add_city_to_proxy_request(json.loads(request.body), request)
        # Publishing requires the CSRF-protected admin view and change permission.
        if unquote(urlsplit(data['api_url']).path).rstrip('/').endswith('/publish-now'):
            return JsonResponse({'error': 'Publish from the event change form.'}, status=403)
        response, error = utils.channel_api_request(data)

        if response is not None:
            try:
                payload = response.json()
            except ValueError:
                payload = {"error": error or response.text}
            return JsonResponse(payload, status=response.status_code, safe=False)
        else:
            return JsonResponse({"error": error}, status=502)
    else:
        return JsonResponse({"error": "Invalid request method"}, status=405)


from django.shortcuts import render, redirect
from django.views import View
from .forms import EventAddForm


class EventAddView(View):
    form_class = EventAddForm
    template_name = 'add_event.html'

    def get(self, request):
        form = self.form_class()
        return render(request, self.template_name, {'form': form})

    def post(self, request):
        form = self.form_class(request.POST, request.FILES)
        today = timezone.now().date()
        events_today = EventsNotApprovedProposed.objects.filter(explored_date__date=today).count()
        if events_today >= 30:
            messages.error(request, 'Добавление мероприятий сегодня больше недоступно.')
            return redirect('add_event')

        if form.is_valid():
            event = form.save(commit=False)
            event.save()
            messages.success(request, 'Мероприятие успешно добавлено!')
            return redirect('add_event')
        return render(request, self.template_name, {'form': form})


class EventAddViewHtmx(View):
    form_class = EventAddForm
    template_name = 'add_event_htmx.html'

    def get(self, request):
        form = self.form_class()
        return render(request, self.template_name, {'form': form})

    def post(self, request):
        form = self.form_class(request.POST, request.FILES)
        today = timezone.now().date()
        events_today = EventsNotApprovedProposed.objects.filter(explored_date__date=today).count()
        if events_today >= 30:
            messages.error(request, 'Добавление мероприятий сегодня больше недоступно.')
            return redirect('add_event')

        if form.is_valid():
            event = form.save(commit=False)
            event.save()
            messages.success(request, 'Мероприятие успешно добавлено!')
            return JsonResponse({
                'success': True,
                'message': 'Мероприятие успешно добавлено json!'
            })
            return redirect('add_event')
        return render(request, self.template_name, {'form': form})

