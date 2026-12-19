"""Synthetic validation on the test branch only. No provider requests."""
import os
import runpy
from unittest.mock import patch
from urllib.error import URLError
from catalog_pipeline import supplemental_sitemaps as sites

def fake(opener, url, **kwargs):
    case = os.environ['SITE_CASE']
    if case == 'offline':
        raise URLError('fixture outage')
    if url.endswith('/sitemap-apps-0.xml'):
        return (['https://appsxray.com/sitemaps/apps-0.xml', 'https://appsxray.com/sitemaps/apps-1.xml'], [])
    if url.endswith('apps-1.xml') and case == 'partial':
        raise TimeoutError()
    return [], ['com.test.google', 'com.sample.leaf' + url[-5]]

with patch.object(sites, '_download', fake):
    runpy.run_module('catalog_pipeline.play_inputs',run_name='__main__')
