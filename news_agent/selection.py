"""Classify small source batches; let Python own identity, grouping and ranking."""
import logging
import re
import json
import time
from hashlib import sha256
from pathlib import Path
from datetime import datetime
from zoneinfo import ZoneInfo
from math import floor
from functools import lru_cache
from .editorial import EditorialError, meets_importance

LOG = logging.getLogger(__name__)
NEWS_CATEGORIES = ['politics', 'economics', 'business', 'technology', 'world']
CATEGORIES = NEWS_CATEGORIES + ['sports', 'entertainment', 'personal_interest']
GENRES = ['breaking_news', 'explainer', 'recap', 'opinion', 'profile']

def primary_category(title, predicted):
    """Resolve unambiguous primary events, rather than secondary AI/weather effects."""
    text = title.casefold()
    if (re.search(r'武器|[导導][弹彈]|[飞飛][弹彈]|\b(?:missile|weapon)\b',text)
            and re.search(r'[试試]射|\btests?\b',text)):
        return 'politics'
    if (re.search(r'[欧歐]股|股市|\b(?:stock markets?|wall street|european stocks)\b',text)
            and re.search(r'收黑|[开開]低|走低|下跌|\b(?:falls?|drops?|slumps?|lower)\b',text)):
        return 'economics'
    if re.search(r'\b(profits?|earnings|acquisition|buyout|merger)\b', text) and not re.search(r'\b(industrial|economy-wide|sector-wide)\b', text):
        return 'business'
    if re.search(r'\b(hurricane|typhoon|earthquake|tsunami)\b', text) and re.search(r'\b(strengthens|forms|hits|strikes|landfall)\b', text):
        return 'world'
    return predicted



def conflict_theme(title):
    """Count military, attack and ceasefire reporting toward the conflict limit."""
    text = title.casefold()
    weapons = (re.search(r'武器|[导導][弹彈]|[飞飛][弹彈]|\b(?:missiles?|weapons?)\b', text)
               and re.search(r'[试試]射|\btests?\b', text))
    naval = (re.search(r'[舰艦]船|[军軍][舰艦]|海[军軍]|\b(?:naval|navy|warships?)\b', text)
             and re.search(r'南海|[紧緊][张張]|[对對]峙|\b(?:tensions?|confrontation|south china sea)\b', text))
    direct_war = re.search(r'停火|停[战戰]|[战戰]事|[战戰]火|[战戰][场場]|前[线線]|空[袭襲]|[炮砲][击擊]|[轰轟]炸|\b(?:ceasefires?|shelling|bombardment|airstrikes?)\b', text)
    conflict_context = re.search(r'伊朗|以色列|加[沙薩]|[乌烏]克[兰蘭]|[军軍][队隊]|[军軍]方|美[军軍]|\b(?:iran|israel|gaza|ukraine|russia|army|military)\b', text)
    attack = re.search(r'攻[击擊]|[袭襲][击擊]|[开開][战戰]|[进進]攻|\b(?:attacks?|strikes?)\b|(?<!trade )\bwar\b', text)
    return bool(weapons or naval or direct_war or (conflict_context and attack))


def oil_market_event(article,timezone):
    """Consolidate the same day's regional stock declines linked to rising oil."""
    title=article['title'].casefold();text=title+' '+article.get('excerpt','').casefold()
    if not article.get('published_at') or primary_category(title,'unknown')!='economics':
        return None
    if not re.search(r'油[价價](?:今天|今日)?(?:大|急|暴|[飙飆])?(?:升|[涨漲])|(?:rising|surging|higher)\s+(?:crude\s+)?oil|oil(?:\s+prices?)?\s+(?:rises?|rose|jumps?|surges?)',text):
        return None
    day=datetime.fromisoformat(article['published_at'].replace('Z','+00:00')).astimezone(ZoneInfo(timezone)).date()
    return 'global_markets_rising_oil_'+day.isoformat().replace('-','_')

def obj(properties):
    return {'type': 'object', 'properties': properties, 'required': list(properties), 'additionalProperties': False}

def rating_schema(ids):
    rating = obj({'category': {'type': 'string', 'enum': CATEGORIES},
        'genre': {'type': 'string', 'enum': GENRES},
        'event_key': {'type': 'string'}, 'is_conflict': {'type': 'boolean'},
        'consequence': {'type': 'integer', 'minimum': 0, 'maximum': 5},
        'global_relevance': {'type': 'integer', 'minimum': 0, 'maximum': 5}})
    return obj({'ratings': obj({aid: rating for aid in ids})})

def classify(catalog, model, system, config):
    ratings = {}
    from .editorial import Model
    from .delivery import atomic_json
    # Reuse only immutable, already validated source assessments. Edition
    # selection, cross-report comparisons and final review still run afresh.
    cache_config = model.config if isinstance(model, Model) else {}
    cache_dir = cache_config.get('cache_dir') if cache_config.get('provider') == 'ollama' else None
    paths = {}
    for article in catalog:
        if not cache_dir: continue
        immutable = {k: v for k, v in article.items() if k not in ('id', 'published_age_hours')}
        fingerprint = json.dumps({'version': 2, 'system': system,
            'source': immutable, 'settings': {k: cache_config.get(k) for k in
                ('provider', 'base_url', 'name', 'context_size', 'max_output_tokens', 'thinking')}},
            ensure_ascii=False, sort_keys=True)
        path = Path(cache_dir) / ('rating-' + sha256(fingerprint.encode()).hexdigest() + '.json')
        paths[article['id']] = path
        try:
            entry = json.loads(path.read_text())
            rating = entry['rating']
            if (0 <= time.time() - entry['created_at'] <= cache_config.get('cache_ttl_seconds', 14400)
                    and valid_rating(rating)):
                ratings[article['id']] = rating
        except (OSError, ValueError, KeyError, TypeError):
            pass
    pending = [article for article in catalog if article['id'] not in ratings]
    LOG.info('Source assessments reused=%d new=%d', len(ratings), len(pending))
    size = config['model'].get('selection_batch_size', 20)
    if not 1 <= size <= 30: raise EditorialError('Selection batch size must be 1–30')
    titles = {a['id']: a['title'] for a in catalog}
    for start in range(0, len(pending), size):
        batch = pending[start:start + size]
        ids = {a['id'] for a in batch}
        payload = {
            'task': 'Rate EVERY supplied article separately. Do not select a newsletter yet. '
                    'Return ratings keyed by the exact article IDs, exactly once each. '
                    'Category describes the topic; genre describes new reporting versus explanation, commentary or profiles. '
                    'Sports news belongs to category sports, even when it is breaking_news. Entertainment belongs to entertainment. '
                    'Company acquisitions/earnings/operations are business; government/diplomatic/legal policy actions are politics; '
                    'economic data, financial markets and trade are economics. A cricket fixture is sports, not business. '
                    'Rate consequence and global_relevance 0–5: 0–2 is minor/local/personal-interest; 3–5 is consequential. '
                    'Use a concise lowercase English event_key for the concrete development. '
                    'Reports of the SAME event must use the SAME key, including existing keys below. '
                    'Different countries/entities/actions must not share a key. is_conflict is true for armed-conflict reporting.',
            # Genre/event identity/impact depend on original reporting. Recency
            # is recalculated by select(), and freshness checked before delivery.
            # An advancing clock must not invalidate unchanged source ratings.
            'articles': [{k:v for k,v in article.items() if k not in ('published_age_hours', 'source_id', 'family')} for article in batch],
            'category_definitions': {'politics': 'government, elections, diplomacy, national laws and government policy',
                'economics': 'macroeconomic data, financial markets, trade and economy-wide conditions',
                'business': 'company transactions, acquisitions, earnings, competition and operations',
                'technology': 'computing, AI, products and significant research breakthroughs',
                'world': 'major public health, disasters and other consequential non-political events',
                'sports': 'fixtures, athletes, competitions and retirements',
                'entertainment': 'actors, films, celebrity events and entertainment features',
                'personal_interest': 'minor local cases, human-interest features, lifestyle and travel'},
            'genre_definitions': {'breaking_news': 'FACTUAL REPORT of a substantive NEW development, announcement, decision, transaction, data release or verified change; this is the eligible news genre',
                'explainer': 'background/how/why analysis without a substantive new development',
                'recap': 'retelling or rounding up previously reported developments',
                'opinion': 'commentary, reviews, letters and author opinions',
                'profile': 'background about a person, place, lifestyle or ongoing topic without a substantive new development'},
            'impact_scale': {'0': 'irrelevant', '1': 'minor or personal-interest', '2': 'limited/local consequence',
                '3': 'significant regional or sector consequence', '4': 'major national/international consequence',
                '5': 'exceptional global consequence'},
            'known_events': {r['event_key']: titles[aid] for aid, r in ratings.items()
                             if r['genre'] == 'breaking_news' and r['category'] in NEWS_CATEGORIES},
            'response_schema': rating_schema([a['id'] for a in batch])}
        LOG.info('Classifying source batch=%d articles=%d', start // size + 1, len(batch))
        for attempt in range(2):
            result = model.ask(system, payload).get('ratings', {})
            try:
                if not isinstance(result, dict) or set(result) != ids:
                    raise EditorialError('Rate every supplied source ID exactly once; do not invent or omit IDs')
                for aid, r in result.items():
                    if isinstance(r, dict) and r.get('genre') in ('sports', 'entertainment', 'personal_interest'):
                        # Interpret legacy assessments using orthogonal topic/genre axes.
                        r['category'], r['genre'] = r['genre'], 'breaking_news'
                    if isinstance(r, dict) and isinstance(r.get('event_key'), str):
                        # An internal grouping label is case/space insensitive;
                        # normalize syntax without changing any source identity.
                        r['event_key'] = re.sub(r'[^a-z0-9_-]+', '_', r['event_key'].casefold()).strip('_')
                    if not valid_rating(r):
                        raise EditorialError(f'Invalid source assessment for {aid}')
                for article in batch:
                    r = result[article['id']]
                    r['category'] = primary_category(article['title'], r['category'])
                ratings.update(result)
                for aid, rating in result.items():
                    if aid in paths:
                        atomic_json(paths[aid], {'created_at': time.time(), 'rating': rating})
                break
            except EditorialError as exc:
                if attempt: raise
                payload['validation_error'] = str(exc)
    return ratings


def valid_rating(rating):
    return (isinstance(rating, dict) and rating.get('category') in CATEGORIES
        and rating.get('genre') in GENRES and type(rating.get('is_conflict')) is bool
        and isinstance(rating.get('event_key'), str)
        and re.fullmatch(r'[a-z0-9_-]{3,100}', rating['event_key']) is not None
        and all(type(rating.get(k)) is int and 0 <= rating[k] <= 5
                for k in ('consequence', 'global_relevance')))

def select(catalog, ratings, config, *, excluded=frozenset(),eligible_primary=None):
    policy, n = config['editorial'], config['newsletter']
    groups = {}
    for article in catalog:
        aid = article['id']; r = ratings[aid]
        if aid in excluded or r['category'] not in NEWS_CATEGORIES or r['genre'] != 'breaking_news':
            continue
        r=dict(r,category=primary_category(article['title'],r['category']),
               is_conflict=r['is_conflict'] or conflict_theme(article['title']))
        key=oil_market_event(article,n['timezone']) or r['event_key']
        group = groups.setdefault(key, [])
        group.append((article, r))
    candidates = []
    for key, reports in groups.items():
        reports.sort(key=lambda ar: ar[0]['published_age_hours'])
        # Retain lower-rated reports for contradiction checks, never as the lead.
        primaries = [(a, r) for a, r in reports
                     if (eligible_primary is None or a['id'] in eligible_primary)
                     and meets_importance(r, policy)]
        if not primaries: continue
        primary, rating = primaries[0]
        scores = {'consequence': rating['consequence'],
                  'timeliness': round(max(0, 5 * (1 - primary['published_age_hours'] / 24)), 2),
                  'credibility': 5 if primary.get('family') in ('BBC', 'AP', 'Reuters', 'NPR') else 4, 'global_relevance': rating['global_relevance']}
        chosen = [primary]
        families = {primary.get('family')}
        for a, _ in reports:
            if a.get('family') not in families:
                chosen.append(a); families.add(a.get('family'))
                if len(chosen) == 3: break
        candidates.append({'event_key': key, 'category': rating['category'],
                           'article_ids': [a['id'] for a in chosen], 'scores': scores,
                           'is_conflict': any(r['is_conflict'] for _, r in reports)})
    candidates.sort(key=lambda e: sum(e['scores'][k] * w for k, w in
        [('consequence', .4), ('timeliness', .2), ('credibility', .2), ('global_relevance', .2)]), reverse=True)
    requested = config.get('model', {}).get('selection_limit', n['max_stories'])
    limit = min(n['max_stories'], max(n['min_stories'], requested))
    required = policy.get('minimum_sections', 3)
    sections = ['politics' if e['category'] == 'world' else e['category'] for e in candidates]
    LOG.info('Qualified events=%d sections=%s', len(candidates), sorted(set(sections)))

    # Prefer higher-ranked reports, but backtrack when they crowd out a
    # required topic or use the conflict allowance needed by another section.
    @lru_cache(None)
    def choose(index, remaining, politics, technology, conflicts, seen):
        if not remaining:
            return () if len(seen) >= required else None
        if len(candidates) - index < remaining or len(seen) + remaining < required:
            return None
        section = sections[index]
        p = politics - (section == 'politics')
        t = technology - (section == 'technology')
        c = conflicts - candidates[index]['is_conflict']
        if min(p, t, c) >= 0:
            tail = choose(index + 1, remaining - 1, p, t, c, seen | {section})
            if tail is not None:
                return (index,) + tail
        return choose(index + 1, remaining, politics, technology, conflicts, seen)

    for count in range(min(limit, len(candidates)), n['min_stories'] - 1, -1):
        indices = choose(0, count, floor(count * policy.get('politics_world_max_share', 1)),
                         floor(count * policy.get('technology_max_share', 1)),
                         floor(count * policy.get('conflict_max_share', 1)), frozenset())
        if indices is not None:
            return [candidates[i] for i in indices]
    raise EditorialError('Insufficient distinct consequential fresh events with the required topic variety')
