import io
import json
import unittest
import urllib.error
import urllib.parse
from unittest.mock import patch

from incident import Incident
from monitoring import BackendError, Monitoring


START, END = "1970-01-01T00:00:00Z", "1970-01-01T00:01:00Z"
MATRIX = {"status": "success", "data": {"resultType": "matrix", "result": [
    {"metric": {"service_name": "frontend"}, "values": [[0, "1"], [10, "NaN"], [60, "2"]]}]}}
TRACE = {"traceID": "abc", "processes": {"p": {"serviceName": "frontend"}, "q": {"serviceName": "profile"}},
         "spans": [{"spanID": "parent", "processID": "p", "operationName": "HTTP GET /hotels",
                    "startTime": 10000000, "duration": 25000, "references": [], "tags": []},
                   {"spanID": "child", "processID": "q", "operationName": "mongo_profile", "startTime": 10002000,
                    "duration": 20000, "references": [{"spanID": "parent", "traceID": "abc", "refType": "CHILD_OF"}],
                    "tags": [{"key": "dependency.name", "value": "mongodb-profile"}]}]}


def response(value):
    return io.BytesIO(json.dumps(value).encode())


class MonitoringTests(unittest.TestCase):
    def setUp(self):
        self.monitoring = Monitoring(Incident("Slow hotel searches", START, END))

    def test_promql_is_encoded_without_rewriting_and_samples_keep_units(self):
        query = 'sum(rate(http_server_request_count_total{service_name="frontend"}[20s]))'
        with patch("urllib.request.urlopen", return_value=response(MATRIX)) as request:
            result = self.monitoring.query_metrics(query, START, END, 10, 5)
        req = request.call_args.args[0]
        parameters = urllib.parse.parse_qs(urllib.parse.urlsplit(req.full_url).query)
        self.assertEqual(req.get_method(), "GET")
        self.assertEqual(parameters["query"], [query])
        self.assertEqual(parameters["limit"], ["6"])
        self.assertEqual(result.data["series"][0]["samples"][1], ["1970-01-01T00:00:10+00:00", "NaN"])
        self.assertEqual(result.sources[0]["response"], MATRIX)

    def test_window_limits_and_trace_ids_are_checked_before_requests(self):
        with patch("urllib.request.urlopen") as request:
            for begin, end, step in (("1969-12-31T23:59:00Z", END, 10), (START, END, 0),
                                     (START, END, float("nan")), (START, START, 10)):
                with self.subTest(begin=begin, end=end, step=step), self.assertRaises(ValueError):
                    self.monitoring.query_metrics("up", begin, end, step, 5)
            with self.assertRaises(ValueError):
                self.monitoring.get_trace("../../control", 0, 5)
        request.assert_not_called()

    def test_partial_results_are_explicit(self):
        payload = {"status": "success", "data": {"resultType": "matrix", "result": [
            {"metric": {"instance": str(i)}, "values": [[10, "1"]]} for i in range(3)]}}
        with patch("urllib.request.urlopen", return_value=response(payload)):
            result = self.monitoring.query_metrics("up", START, END, 10, 2)
        self.assertTrue(result.data["partial"])
        self.assertEqual(result.data["returned_series"], 2)
        self.assertEqual(len(result.sources[0]["response"]["data"]["result"]), 3)

    def test_loki_preserves_duplicate_logs_and_marks_sampling(self):
        payload = {"status": "success", "data": {"resultType": "streams", "result": [
            {"stream": {"service_name": "profile"}, "values": [["10000000000", '{"event":"lookup"}'],
                                                                   ["10000000000", '{"event":"lookup"}'],
                                                                   ["20000000000", "plain text"]]}]}}
        with patch("urllib.request.urlopen", return_value=response(payload)) as request:
            result = self.monitoring.query_logs('{service_name="profile"} | json', START, END, 10, 2)
        self.assertEqual(len(result.data["entries"]), 2)
        self.assertTrue(result.data["partial"])
        self.assertEqual(result.data["entries"][0]["fields"], {"event": "lookup"})
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(request.call_args.args[0].full_url).query)
        self.assertEqual(query["end"], ["60000000000"])

    def test_logql_aggregations_are_numeric_and_aligned_samples_are_excluded(self):
        payload = {"status": "success", "data": {"resultType": "matrix", "result": [
            {"metric": {}, "values": [[-10, "100"], [10, "3"], [70, "100"]]}]}}
        with patch("urllib.request.urlopen", return_value=response(payload)):
            result = self.monitoring.query_logs('sum(count_over_time({job="hotel-reservation"}[10s]))', START, END)
        self.assertEqual(result.data["result_type"], "matrix")
        self.assertEqual(result.data["series"][0]["samples"], [["1970-01-01T00:00:10+00:00", "3"]])
        self.assertEqual(result.data["alignment_samples_excluded"], 2)

    def test_find_traces_passes_service_operation_duration_and_microsecond_times(self):
        with patch("urllib.request.urlopen", return_value=response({"data": [TRACE]})) as request:
            result = self.monitoring.find_traces("frontend", "HTTP GET /hotels", START, END, 20, 5)
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(request.call_args.args[0].full_url).query)
        self.assertEqual(query["end"], ["60000000"])
        self.assertEqual(query["minDuration"], ["20ms"])
        self.assertEqual(query["operation"], ["HTTP GET /hotels"])
        self.assertEqual(result.data["traces"][0]["max_matching_duration_ms"], 25)
        self.assertEqual(result.data["traces"][0]["services"], ["frontend", "profile"])

    def test_get_trace_preserves_parent_graph_and_paginates(self):
        with patch("urllib.request.urlopen", side_effect=lambda *a, **k: response({"data": [TRACE]})):
            first = self.monitoring.get_trace("abc", 0, 1)
            second = self.monitoring.get_trace("abc", first.data["next_offset"], 1)
        self.assertTrue(first.data["partial"])
        self.assertFalse(second.data["partial"])
        self.assertEqual(second.data["spans"][0]["parents"][0]["spanID"], "parent")
        self.assertEqual(second.data["spans"][0]["tags"]["dependency.name"], "mongodb-profile")
        self.assertEqual(second.data["spans"][0]["duration_ms"], 20)

    def test_empty_operation_search_returns_exact_service_operation_names(self):
        with patch('urllib.request.urlopen', side_effect=[response({'data': []}),
                response({'data': [{'name': 'HTTP GET /lookup', 'spanKind': 'server'}]})]):
            result = self.monitoring.find_traces('gateway', 'GET /lookup', START, END, 20, 5)
        self.assertEqual(result.data['traces'], [])
        self.assertEqual(result.data['available_operations_if_empty'], ['HTTP GET /lookup'])
        self.assertEqual(len(result.sources), 2)

    def test_query_and_http_errors_retain_source_details(self):
        with patch("urllib.request.urlopen", return_value=response({"status": "error", "error": "invalid PromQL"})):
            with self.assertRaisesRegex(BackendError, "invalid PromQL") as error:
                self.monitoring.query_metrics("bad", START, END)
        self.assertEqual(error.exception.source["response"]["error"], "invalid PromQL")
        http_error = urllib.error.HTTPError("http://local", 400, "Bad query", {}, io.BytesIO(b"invalid LogQL"))
        with patch("urllib.request.urlopen", side_effect=http_error):
            with self.assertRaisesRegex(BackendError, "invalid LogQL") as error:
                self.monitoring.query_logs("bad", START, END)
        self.assertEqual(error.exception.source["http_status"], 400)

    def test_get_trace_outside_window_is_rejected(self):
        incident = Incident("Slow", "1970-01-01T01:00:00Z", "1970-01-01T01:01:00Z")
        with patch("urllib.request.urlopen", return_value=response({"data": [TRACE]})):
            with self.assertRaisesRegex(BackendError, "does not overlap"):
                Monitoring(incident).get_trace("abc")

    def test_oversized_output_retains_source_and_requires_refinement(self):
        payload = {"status": "success", "data": {"resultType": "streams", "result": [
            {"stream": {}, "values": [["10000000000", "x" * 2000]]}]}}
        with patch("urllib.request.urlopen", return_value=response(payload)):
            with self.assertRaisesRegex(BackendError, "response budget") as error:
                Monitoring(self.monitoring.incident, max_chars=1000).query_logs('{job="test"}', START, END)
        self.assertEqual(error.exception.source["response"], payload)
