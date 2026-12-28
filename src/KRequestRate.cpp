#include "KRequestRate.h"
#include <map>
#include <string>
#include "KConfig.h"
#include "KMutex.h"
#include "kselector.h"

namespace {
	struct rate_bucket {
		double tokens;
		int64_t msec;
	};
	typedef std::map<std::string, rate_bucket> rate_table;

	rate_table buckets;
	KMutex buckets_lock;

	/* The table is bounded so a scan with many source addresses cannot make it
	 * grow without limit. When it is full, idle entries are dropped first; if
	 * every entry is still active, the new address is not tracked and the
	 * request is allowed. Failing open here is deliberate: a full table must
	 * not turn into an outage for addresses that were never over budget. */
	const size_t max_tracked_ips = 8192;

	void sweep_idle(int64_t now, int64_t idle_msec) {
		for (rate_table::iterator it = buckets.begin(); it != buckets.end();) {
			if (now - (*it).second.msec >= idle_msec) {
				buckets.erase(it++);
			} else {
				++it;
			}
		}
	}
}

void krate_reset() {
	KLocker locker(&buckets_lock);
	buckets.clear();
}

bool krate_allow_request(const char* client_ip) {
	unsigned rate = conf.req_rate;
	if (rate == 0 || client_ip == nullptr || client_ip[0] == '\0') {
		return true;
	}
	unsigned burst = conf.req_burst > 0 ? conf.req_burst : rate;
	const int64_t now = kgl_monotonic_msec();
	/* A bucket that has been idle long enough to refill is indistinguishable
	 * from a fresh one, so this is also the sweep threshold. */
	int64_t idle_msec = (int64_t)((double)burst * 1000.0 / (double)rate) + 1000;
	bool allowed = true;
	KLocker locker(&buckets_lock);
	rate_table::iterator it = buckets.find(client_ip);
	if (it == buckets.end()) {
		if (buckets.size() >= max_tracked_ips) {
			sweep_idle(now, idle_msec);
			if (buckets.size() >= max_tracked_ips) {
				return true;
			}
		}
		rate_bucket fresh;
		fresh.tokens = (double)burst;
		fresh.msec = now;
		it = buckets.insert(std::make_pair(std::string(client_ip), fresh)).first;
	}
	rate_bucket& bucket = (*it).second;
	if (now > bucket.msec) {
		bucket.tokens += (double)(now - bucket.msec) * (double)rate / 1000.0;
		if (bucket.tokens > (double)burst) {
			bucket.tokens = (double)burst;
		}
		bucket.msec = now;
	}
	if (bucket.tokens >= 1.0) {
		bucket.tokens -= 1.0;
	} else {
		allowed = false;
	}
	return allowed;
}
