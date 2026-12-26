"""웹 대화상자 층 브리지 계약."""

from . import web_dialogs_data, web_translation_data
from .web_contract_types import Argument, BridgeContract

DIALOGS = BridgeContract(
    name='dialogs', interface='DialogsBridge',
    slots={'snapshot': (),
           'modalState': (Argument('open', int, 'number'),),
           'contentSize': (Argument('id', str, 'string'), Argument('width', int, 'number'), Argument('height', int, 'number')),
           'act': (Argument('id', str, 'string'), Argument('action', str, 'string'), Argument('payload', str, 'string')),
           'undoTags': (Argument('id', str, 'string'),)},
    signals={'dialogsChanged': str},
    data_types=(web_translation_data.TranslationSelectionData, web_translation_data.TranslationModelData,
                web_translation_data.TranslationProviderData, web_translation_data.TranslationSettingsData,
                web_translation_data.TranslationApiPresetData, web_translation_data.TranslationApiKeyData,
                web_translation_data.TranslationApiSettingsData, web_translation_data.TranslationApiDraftData,
                web_translation_data.TranslationApiCheckData,
                web_translation_data.TranslationCliActionData, web_translation_data.TranslationCliTaskData,
                web_translation_data.TranslationCliNoticeData, web_translation_data.TranslationCliData,
                web_translation_data.TranslationGemmaDraftData, web_translation_data.TranslationGemmaFileData,
                web_translation_data.TranslationGemmaTaskData, web_translation_data.TranslationGemmaNoticeData,
                web_translation_data.TranslationGemmaData, web_translation_data.TranslationGemmaSummaryData,
                web_dialogs_data.DialogRow, web_dialogs_data.SegmentValuesData,
                web_dialogs_data.SegmentRowData, web_dialogs_data.DialogValues,
                web_dialogs_data.SuggestedVideoData, web_dialogs_data.SuggestionsData,
                web_dialogs_data.DialogData, web_dialogs_data.TagUndoData, web_dialogs_data.DialogSnapshot),
)
