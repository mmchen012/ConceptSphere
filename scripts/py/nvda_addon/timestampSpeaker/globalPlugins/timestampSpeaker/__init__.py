# Timestamp Speaker: an NVDA global plugin.

import globalPluginHandler
from speech.extensions import filter_speechSequence

from .converter import convertTimestamps


class GlobalPlugin(globalPluginHandler.GlobalPlugin):
	"""Convert timestamp-shaped text immediately before NVDA speaks it."""

	def __init__(self, *args, **kwargs):
		super().__init__(*args, **kwargs)
		self._speechFilter = self._filterSpeechSequence
		filter_speechSequence.register(self._speechFilter)

	def terminate(self, *args, **kwargs):
		filter_speechSequence.unregister(self._speechFilter)
		super().terminate(*args, **kwargs)

	@staticmethod
	def _filterSpeechSequence(speechSequence):
		return [
			convertTimestamps(item) if isinstance(item, str) else item
			for item in speechSequence
		]

