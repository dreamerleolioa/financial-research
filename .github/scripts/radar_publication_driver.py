"""Share elapsed foreground time between required publication and background dates."""
from collections import deque


class PublicationSchedule:
    def __init__(self, jobs):
        self.dates = {'publication': deque(), 'maintenance': deque()}
        self.seconds = dict.fromkeys(self.dates, 0.0)
        for job in jobs:
            self.dates[job['service_class']].append(job)

    def __bool__(self):
        return any(self.dates.values())

    def take(self):
        preferred = 'publication' if self.seconds['publication'] <= 3 * self.seconds['maintenance'] else 'maintenance'
        if not self.dates[preferred]:
            preferred = 'maintenance' if preferred == 'publication' else 'publication'
        return self.dates[preferred].popleft()

    def finish(self, job, seconds, *, again, service_class=None):
        self.seconds[job['service_class']] += seconds
        if again:
            category = service_class or job['service_class']
            self.dates[category].append({**job, 'service_class': category})
