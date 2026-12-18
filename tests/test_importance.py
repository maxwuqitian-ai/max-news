import pytest

from news_agent.editorial import EditorialError, validate
from news_agent.selection import select


@pytest.mark.parametrize('dimension,score', [('consequence', 3), ('global_relevance', 2)])
def test_minor_story_cannot_fill_a_slot(config, artifacts, dimension, score):
    articles, edition = artifacts
    edition['stories'][0]['scores'][dimension] = score
    with pytest.raises(EditorialError, match='importance threshold'):
        validate(edition, articles, config, edition['date'])


def test_only_lead_evidence_can_qualify_event(config):
    config['newsletter'].update(min_stories=4, max_stories=4)
    catalog = [dict(id=str(i), title=f'Report {i}', family=str(i), published_age_hours=i)
               for i in range(5)]
    ratings = {str(i): dict(category=category, genre='breaking_news', event_key=f'event_{i}',
                           is_conflict=False, consequence=4, global_relevance=3)
               for i, category in enumerate(['business', 'business', 'politics', 'technology', 'economics'])}
    ratings['0'].update(global_relevance=1)
    ratings['1'].update(event_key='event_0', consequence=2, global_relevance=5)
    with pytest.raises(EditorialError, match='Insufficient'):
        select(catalog, ratings, config)
    ratings['1'].update(consequence=5)
    with pytest.raises(EditorialError, match='Insufficient'):
        select(catalog, ratings, config, eligible_primary={'0', '2', '3', '4'})
    events = select(catalog, ratings, config)
    event = next(e for e in events if e['event_key'] == 'event_0')
    assert event['article_ids'] == ['1', '0']
    assert event['scores']['consequence'] == 5


def test_selection_reserves_room_for_qualifying_third_section(config):
    config['newsletter'].update(min_stories=4, max_stories=4)
    catalog = [dict(id=str(i), title=str(i), published_age_hours=i) for i in range(5)]
    ratings = {str(i): dict(category=category, genre='breaking_news', event_key=f'event_{i}',
                            is_conflict=False, consequence=4, global_relevance=4)
               for i, category in enumerate(['business', 'economics', 'business', 'economics', 'politics'])}
    assert [e['event_key'] for e in select(catalog, ratings, config)] == [
        'event_0', 'event_1', 'event_2', 'event_4']
