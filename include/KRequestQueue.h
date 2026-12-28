#ifndef KREQUESTQUEUE_H
#define KREQUESTQUEUE_H
#include "KCountable.h"
#include "kthread.h"
#include "kfiber_sync.h"
#ifdef ENABLE_REQUEST_QUEUE
class KSink;
struct KQueueWait;
class KRequestQueue : public KCountableEx
{
public:
	struct Snapshot {
		int active;
		int waiting;
		int total;
		int workers;
		unsigned limit;
	};
	Snapshot snapshot() const
	{
		KLocker guard(&lock);
		return { active, total - active, total, workers, limit };
	}
	unsigned getMaxWorker()
	{
		return snapshot().workers;
	}
	unsigned getMaxQueue()
	{
		return snapshot().limit;
	}
	unsigned getQueueSize()
	{
		return snapshot().waiting;
	}
	unsigned getWorkerCount()
	{
		return snapshot().active;
	}
	int getBusyCount()
	{
		return snapshot().total;
	}
		
	KRequestQueue()
	{
		klist_init(&pending);
	}
	~KRequestQueue()
	{
		assert(klist_empty(&pending));
	}
	void set(unsigned max_worker, unsigned max_queue);
	void stop();
	enum class Admission { Ready, Busy, Expired, Disconnected };
	Admission start(int64_t deadline, KSink* client);
private:
	friend struct KQueueWait;
	kfiber_waiter* admit_locked();
	mutable KMutex lock;
	kgl_list pending;
	int active = 0;
	int total = 0;
	int workers = 1;
	unsigned limit = 0;
};
#endif
#endif

