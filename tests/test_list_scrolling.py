"""Native scrolling and percentage seeking on the full filtered file list."""

import re

import pytest
from PIL import Image
from playwright.sync_api import expect
from test_browser_workflow import _serve_app

from dedupe.borders import BORDER_LEVELS_SIGNATURE, BORDER_SIGNATURE
from dedupe.grouping import build_crop_groups
from dedupe.models import FileRecord, GroupKind, MediaType, ReviewGroup, ScanResult
from dedupe.web.app import create_app

pytestmark = pytest.mark.e2e


@pytest.fixture
def long_gallery(tmp_path, request):
    media = tmp_path / 'photos'
    media.mkdir()
    source = tmp_path / 'source.png'
    Image.new('RGB', (48, 32), 'teal').save(source)
    records = []
    for index in range(1200):
        path = media / f'{index:04d}-{"even" if index % 2 == 0 else "odd"}.png'
        path.hardlink_to(source)
        stat = path.stat()
        records.append(FileRecord(path=str(path), size=stat.st_size, mtime=stat.st_mtime,
                                  media_type=MediaType.IMAGE, extension='.png', width=48, height=32))
    groups = []
    mode = getattr(request, 'param', None)
    if mode == 'similar':
        groups = [ReviewGroup(id=f'sim-{i}', kind=GroupKind.SIMILAR, media_type=MediaType.IMAGE,
                              members=[m, records[i + 400]], suggested_keep=m.path)
                  for i, m in enumerate(records[:300])]
    elif mode == 'crop':
        for m in records[:250]:
            m.border_crop = '2,2,46,30,48,32'
            m.border_signature = BORDER_SIGNATURE
            m.border_levels_signature = BORDER_LEVELS_SIGNATURE
        groups = build_crop_groups(records[:250])
    app = create_app(ScanResult(roots=[str(media)], files=records, groups=groups),
                     review_session_path=tmp_path / 'review.json')
    app.config['DEDUPE_CACHE_PATH'] = str(tmp_path / 'cache.sqlite3')
    with _serve_app(app) as url:
        yield url


def _seek(page, selector, percent):
    page.locator(selector).evaluate('''(el, value) => {
      el.value = value;
      el.dispatchEvent(new Event('input', { bubbles: true }));
      el.dispatchEvent(new Event('change', { bubbles: true }));
    }''', percent)


@pytest.mark.parametrize('mobile', [False, True], ids=['pane', 'document'])
def test_large_gallery_scroll_and_seek(page, long_gallery, mobile):
    if mobile:
        page.set_viewport_size({'width': 600, 'height': 800})
    errors = []
    page.on('pageerror', lambda error: errors.append(str(error)))
    page.goto(long_gallery)
    page.locator('.tab[data-kind="all_files"]').click()
    cards = page.locator('#members .triage-card')
    expect(cards.first.locator('.name')).to_have_text('0000-even.png')
    last = '#members [data-index="1199"] .name'
    # The native scrollbar alone can jump to the last file on the first paint.
    page.evaluate('''() => {
      const port = getComputedStyle(main).overflowY === 'auto' ? main : document.scrollingElement;
      port.scrollTop = port.scrollHeight;
    }''')
    expect(page.locator(last)).to_have_text('1199-odd.png')
    assert cards.count() <= 100
    bar = page.locator('#membersPosition .scroll-percent')
    expect(bar).to_have_text('100%')

    page.locator('#resultSearch').fill('even.png')
    expect(page.locator('#memberFilterNote')).to_contain_text('600 of 1200')
    slider = '#membersPosition input'
    _seek(page, slider, 0)
    expect(bar).to_have_text('0%')
    _seek(page, slider, 50)
    expect(bar).to_have_text('50%')
    _seek(page, slider, 100)
    expect(cards.last.locator('.name')).to_have_text('1198-even.png')
    expect(bar).to_have_text('100%')
    assert cards.count() <= 100
    assert page.locator('#members .card[data-path$="odd.png"]').count() == 0
    cards.last.locator('.enlarge-candidate').click(force=True)
    expect(page.locator('#lbCounter')).to_have_text('600 / 600')
    page.keyboard.press('Escape')
    page.locator('#btnFocusView').click()
    _seek(page, slider, 100)
    expect(page.locator('#memberPagination .member-page-summary')).to_have_text('600 of 600')
    expect(bar).to_have_text('100%')
    page.locator('#resultSearch').fill('no such file')
    expect(page.locator('#membersPosition')).to_be_hidden()
    assert not errors


@pytest.mark.parametrize('long_gallery', ['similar'], indirect=True)
def test_board_scrubs_the_filtered_rows(page, long_gallery):
    page.goto(long_gallery)
    page.locator('.tab[data-kind="similar"]').click()
    page.locator('#boardSearch').fill('even.png')
    expect(page.locator('#boardFilteredText')).to_contain_text('150 of 300')
    _seek(page, '#boardRowsPosition input', 100)
    rows = page.locator('#boardRows .board-row')
    expect(rows.last).to_have_attribute('aria-label', 'Group 150 of 150: 2 files, 0 marked for removal')
    expect(page.locator('#boardRowsPosition .scroll-percent')).to_have_text('100%')
    assert rows.count() < 100
    _seek(page, '#boardRowsPosition input', 0)
    expect(rows.first.locator('.board-row-num')).to_have_text('1')


@pytest.mark.parametrize('long_gallery', ['crop'], indirect=True)
def test_filtered_crop_pages_use_the_full_matching_range(page, long_gallery):
    page.goto(long_gallery)
    page.locator('.tab[data-kind="crop"]').click()
    page.locator('#resultSearch').fill('even.png')
    summary = page.locator('#memberPagination .member-page-summary')
    expect(summary).to_have_text('1–50 of 125')
    _seek(page, '#membersPosition input', 100)
    expect(summary).to_have_text('101–125 of 125')
    expect(page.locator('#members .crop-card')).to_have_count(25)
    expect(page.locator('#members .crop-card').last).to_have_attribute(
        'data-path', re.compile('0248-even.png$'))
    expect(page.locator('#membersPosition .scroll-percent')).to_have_text('100%')
    _seek(page, '#membersPosition input', 0)
    expect(summary).to_have_text('1–50 of 125')
