local t
function setup(thread)
    t = thread
end
function init(args)
    failures = 0
    verified = 0
    expected = ""
    if args[1] == "id" then
        expected = "42"
    elseif args[1] == "post" then
        wrk.method = "POST"
        wrk.body = "test"
        wrk.headers["Content-Type"] = "text/plain"
    end
end
function response(status, headers, body)
    if status ~= 200 or body ~= expected then failures = failures + 1 end
    verified = verified + 1
end
function done(summary, latency, requests)
    local err = summary.errors
    local failed = err.connect + err.read + err.write + err.status + err.timeout + t:get("failures")
    io.write(string.format("RECEIPT %d %d %d %d %d %d\n", summary.requests, summary.duration, t:get("verified"), failed, latency:percentile(50), latency:percentile(99)))
end
