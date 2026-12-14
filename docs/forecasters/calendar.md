# Local calendar inputs

Set `job.timezone` to the site's IANA zone, for example `Europe/Brussels` or `Europe/Zurich`. Training bins, weekday, weekends, holiday flags and local comparisons follow civil time. The API accepts aware instants for cutoffs and issues. Date exceptions are local dates.

With no calendar, the model still knows the local clock and weekday. Use `job.options.calendar` for additional information. This example is illustrative.

```json
{
  "country": "CH",
  "subdivision": "TI",
  "version": "site-2025-v1",
  "available_from": "2024-12-15T00:00:00Z",
  "school_coverage": [{"start":"2025-01-01","end":"2025-12-31"}],
  "school_periods": [{"start":"2025-02-24","end":"2025-02-28"}],
  "closed_dates": ["2025-05-02"],
  "open_dates": ["2025-05-03"]
}
```

- **Public holidays** come from the installed `holidays` library. Preview a year with `POST management/holidays`. Check the country and optional subdivision against the site. For Belgium start with `{"country":"BE"}`. Company-specific substitute days need explicit input.
- **School periods** use inclusive local date ranges. Within `school_coverage`, dates outside the holiday ranges are ordinary school days. Outside coverage the feature is unknown. Supply the full set for the claimed coverage. A single example period is incomplete for a full year.
- **Site exceptions** describe known openings and closures. A date cannot be in both lists. A public or school holiday does not necessarily close a site. SIM blocks new arrivals on explicit closures and lets existing connections end. Regression and calendar-enabled Timestral use indicators that allow a nonzero forecast.
- **Provenance** matters for a fair comparison. Record `version` and an aware `available_from` when the schedule became known. The worker skips forecasts before this timestamp. Use a new candidate for revised dates.

To prepare a school-calendar export, run the helper separately with the site's actual group. This example queries the Flemish community.

```sh
uv run --locked python -m scripts.import_ev_school_calendar --country BE --group BE-NL \
  --start 2025-01-01 --end 2025-12-31 --version be-nl-2025
```

Review the returned periods and retrieval time before including the fields. The inference worker uses stored values offline. To measure the effect, compare two candidates with identical training and test intervals, with and without the added calendar. Look at holiday counts and errors separately from the overall average.
