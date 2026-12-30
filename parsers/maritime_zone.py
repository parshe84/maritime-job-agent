"""Master bulk listings. Stop on HTTP errors and keep other boards running."""
from .watchboards import scan


def fetch_vacancies(config):
    url = "https://maritime-zone.com/en/vacancy-job-deck-master-ship_type-bulk_carrier"
    return scan("maritime_zone", {
        "urls": [url, url + "?page=2", url + "?page=3"],
        "path": r"/en/vacancy/\d+$",
        "rank_page": True,
    }, config)
