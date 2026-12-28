#include <string.h>
#include <string>
#include "KRequestQueue.h"
#include "kthread.h"
#include "kselectable.h"
#include "http.h"
#include "kselector.h"
#include "kmalloc.h"
#ifdef ENABLE_REQUEST_QUEUE
#include "KHttpSink.h"
#include <map>
#ifndef _WIN32
#include <poll.h>
#endif
KRequestQueue globalRequestQueue;

// A stack-owned link permits constant-time withdrawal from anywhere in the FIFO.
// Only the thread that unlinks it under the queue lock may wake the fiber.
struct KQueueWait {
	kgl_list link;
	KRequestQueue* queue;
	kfiber_waiter* waiter;
	SOCKET fd;
	bool armed;
	void detach() {
		klist_remove(&link);
		link.next = nullptr;
	}
	bool withdraw() {
		KLocker guard(&queue->lock);
		if (!link.next) return false;
		detach();
		queue->total--;
		return true;
	}
};

namespace {
	// One tick per selector with timed waits, not one callback per request per poll.
	using Deadlines = std::multimap<int64_t, KQueueWait*>;
	thread_local Deadlines deadlines;
	thread_local kselector_tick* deadline_tick = nullptr;
	thread_local size_t monitored = 0;
	thread_local int64_t next_probe = 0;
	constexpr int probe_interval_ms = 250;
	constexpr int expired = -1, disconnected = -2;

	// POLLERR identifies a socket error without consuming data or treating a
	// client's write-half-close as cancellation. Never poll a shared H2/H3 fd.
	void check_resets() {
		constexpr unsigned batch = 128;
		pollfd sockets[batch];
		KQueueWait* waits[batch];
		kfiber_waiter* cancelled = nullptr;
		auto it = deadlines.begin();
		while (it != deadlines.end()) {
			unsigned count = 0;
			while (it != deadlines.end() && count < batch) {
				auto wait = (it++)->second;
				if (!ksocket_opened(wait->fd)) continue;
				sockets[count] = { wait->fd, POLLIN, 0 };
				waits[count++] = wait;
			}
			if (!count || poll(sockets, count, 0) <= 0) continue;
			for (unsigned i = 0; i < count; ++i) {
				if ((sockets[i].revents & POLLERR) && waits[i]->withdraw()) {
					waits[i]->waiter->next = cancelled;
					cancelled = waits[i]->waiter;
				}
			}
		}
		// Wake only after finishing the scan: a local wakeup can destroy a wait.
		kfiber_wakeup_all_waiter(cancelled, disconnected);
	}

	int expire_waiters(void*, int) {
		auto now = kgl_monotonic_msec();
		if (monitored && now >= next_probe) {
			next_probe = now + probe_interval_ms;
			check_resets();
		}
		while (!deadlines.empty()) {
			auto first = deadlines.begin();
			now = kgl_monotonic_msec();
			auto left = first->first - now;
			if (left > 0 && !kgl_get_tls_selector()->shutdown) {
				if (monitored && next_probe > now && next_probe - now < left) left = next_probe - now;
				return left < SELECTOR_TMO_MSEC ? (int)left : SELECTOR_TMO_MSEC;
			}
			auto wait = first->second;
			deadlines.erase(first);
			wait->armed = false;
			// A local wakeup switches fibers immediately and can destroy wait.
			if (wait->withdraw()) kfiber_wakeup_waiter(wait->waiter, expired);
		}
		return 0;
	}
}

kfiber_waiter* KRequestQueue::admit_locked() {
	kfiber_waiter* first = nullptr;
	auto tail = &first;
	while (!klist_empty(&pending) && active < workers) {
		auto wait = kgl_list_data(pending.next, KQueueWait, link);
		wait->detach();
		active++;
		*tail = wait->waiter;
		tail = &wait->waiter->next;
	}
	*tail = nullptr;
	return first;
}

void KRequestQueue::set(unsigned max_worker, unsigned max_queue) {
	kfiber_waiter* wake;
	{
		KLocker guard(&lock);
		workers = (int)max_worker > 0 ? (int)max_worker : 1;
		limit = max_queue;
		wake = admit_locked();
	}
	kfiber_wakeup_all_waiter(wake, 0);
}

void KRequestQueue::stop() {
	kfiber_waiter* wake;
	{
		KLocker guard(&lock);
		assert(active > 0 && total >= active);
		active--;
		total--;
		wake = admit_locked();
	}
	kfiber_wakeup_all_waiter(wake, 0);
}

KRequestQueue::Admission KRequestQueue::start(int64_t deadline, KSink* client) {
	auto fiber = kfiber_self2();
	CHECK_FIBER(fiber);
	auto selector = fiber->base.selector;
	KQueueWait wait{ {}, this, &fiber->base, INVALID_SOCKET, false };
	Deadlines::iterator timer;
	{
		KLocker guard(&lock);
		if (limit && (unsigned)total >= limit) return Admission::Busy;
		if (active < workers) {
			total++;
			active++;
			return Admission::Ready;
		}
		if (deadline) {
			if (!deadline_tick) {
				deadline_tick = kselector_new_tick(expire_waiters, nullptr);
				if (!deadline_tick || !kselector_register_tick(deadline_tick)) {
					if (deadline_tick) xfree(deadline_tick);
					deadline_tick = nullptr;
					return Admission::Busy;
				}
			}
			if (auto http = dynamic_cast<KHttpSink*>(client)) wait.fd = http->get_connection()->st.fd;
			timer = deadlines.emplace(deadline, &wait);
			if (ksocket_opened(wait.fd) && monitored++ == 0) next_probe = kgl_monotonic_msec() + probe_interval_ms;
			wait.armed = true;
			selector->count++;
		}
		total++;
		fiber->base.wait_obj = this;
		klist_append(&pending, &wait.link);
	}
	const int result = __kfiber_wait(fiber, this);
	if (!deadline) return Admission::Ready;
	selector->count--;
	if (ksocket_opened(wait.fd)) monitored--;
	if (wait.armed) deadlines.erase(timer);
	if (deadlines.empty() && deadline_tick) {
		kselector_close_tick(deadline_tick);
		deadline_tick = nullptr;
	}
	if (result == disconnected) return Admission::Disconnected;
	if (result == expired) return Admission::Expired;
	// The slot may have been handed off between two periodic polls.
	pollfd socket{ wait.fd, POLLIN, 0 };
	if (ksocket_opened(wait.fd) && poll(&socket, 1, 0) > 0 && (socket.revents & POLLERR)) {
		stop();
		return Admission::Disconnected;
	}
	return Admission::Ready;
}
#endif
