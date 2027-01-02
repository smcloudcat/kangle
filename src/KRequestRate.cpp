#include "KRequestRate.h"
#include <map>
#include <string>
#include <atomic>
#include "KMutex.h"
#include "kselector.h"

namespace {
	struct rate_bucket {
		double tokens;
		int64_t msec;
	};
	typedef std::map<std::string, rate_bucket> rate_table;

	struct rate_state {
		rate_table buckets;
		rate_bucket overflow{};
		bool overflow_started = false;
		int64_t next_sweep = 0;
	};
	rate_state business, management;
	KMutex buckets_lock;
	std::atomic<bool> enabled(false);
	unsigned request_rate = 0, request_burst = 0;

	/* The table is bounded so a scan with many source addresses cannot make it
	 * grow without limit. When it is full, idle entries are dropped first; if
	 * every entry is still active, the new address is not tracked and the
	 * business request is allowed, preserving the historical policy. Unknown
	 * management addresses share a bounded overflow bucket instead, so filling
	 * its table cannot disable management request limiting. */
	const size_t max_tracked_ips = 8192;

	void sweep_idle(rate_state& state, int64_t now, int64_t idle_msec) {
		if (now < state.next_sweep) return;
		state.next_sweep = now + 1000;
		auto& buckets = state.buckets;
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
	business = rate_state{};
	management = rate_state{};
}

void krate_configure(unsigned rate, unsigned burst) {
	unsigned capacity = rate == 0 ? 0 : (burst > 0 ? burst : rate);
	KLocker locker(&buckets_lock);
	if (request_rate == rate && request_burst == capacity) return;
	business = rate_state{};
	management = rate_state{};
	request_rate = rate;
	request_burst = capacity;
	enabled.store(rate != 0, std::memory_order_relaxed);
}

bool krate_allow_request(const char* client_ip, KRequestRateClass request_class) {
	if (!enabled.load(std::memory_order_relaxed) || client_ip == nullptr || client_ip[0] == '\0') {
		return true;
	}
	KLocker locker(&buckets_lock);
	unsigned rate = request_rate, burst = request_burst;
	if (rate == 0) return true;
	const int64_t now = kgl_monotonic_msec();
	/* A bucket that has been idle long enough to refill is indistinguishable
	 * from a fresh one, so this is also the sweep threshold. */
	int64_t idle_msec = (int64_t)((double)burst * 1000.0 / (double)rate) + 1000;
	auto& state = request_class == KRequestRateClass::Management ? management : business;
	auto& buckets = state.buckets;
	rate_bucket* selected = nullptr;
	rate_table::iterator it = buckets.find(client_ip);
	if (it == buckets.end()) {
		if (buckets.size() >= max_tracked_ips) {
			sweep_idle(state, now, idle_msec);
			if (buckets.size() >= max_tracked_ips) {
				if (request_class != KRequestRateClass::Management) return true;
				if (!state.overflow_started) {
					state.overflow = { (double)burst, now };
					state.overflow_started = true;
				}
				selected = &state.overflow;
			}
		}
		if (!selected) {
			rate_bucket fresh{ (double)burst, now };
			it = buckets.insert(std::make_pair(std::string(client_ip), fresh)).first;
		}
	}
	rate_bucket& bucket = selected ? *selected : it->second;
	if (now > bucket.msec) {
		bucket.tokens += (double)(now - bucket.msec) * (double)rate / 1000.0;
		if (bucket.tokens > (double)burst) {
			bucket.tokens = (double)burst;
		}
		bucket.msec = now;
	}
	if (bucket.tokens >= 1.0) {
		bucket.tokens -= 1.0;
		return true;
	}
	return false;
}
