import 'dart:async';

import 'package:flutter/foundation.dart';
import 'package:flutter/services.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:wakelock_plus/wakelock_plus.dart';

import '../../../shared/api/providers.dart';
import '../../chat/api/assistant_api.dart';
import '../../chat/state/assistant_controller.dart';
import '../api/voice_events.dart';
import '../api/voice_socket.dart';
import '../audio/call_audio.dart';
import '../audio/mic_permission.dart';
import '../audio/pcm_codec.dart';
import '../audio/tones.dart';
import '../platform/system_voice_call.dart';
import 'voice_call_reducer.dart';
import 'voice_call_state.dart';

/// What the call touches outside Dart, so tests can hand in fakes.
class VoiceCallDeps {
  const VoiceCallDeps({
    required this.connector,
    required this.audio,
    required this.permission,
    required this.ensureAssistant,
    this.showVoiceInput = _noVoiceInput,
    this.now = DateTime.now,
    this.haptic = _haptic,
    this.keepScreenOn = _keepScreenOn,
    this.systemCall = const NoopSystemVoiceCall(),
  });

  final VoiceConnector connector;
  final CallAudio Function() audio;
  final MicPermission permission;

  /// `POST /api/assistant/ensure`, for a socket closed with 4404.
  final Future<void> Function(AssistantScope scope) ensureAssistant;

  /// Words the call handed to the assistant (`turn{accepted}` with `text`):
  /// shown in the conversation as a pending user bubble until the assistant
  /// claims the turn and the server's message, under the same client id,
  /// takes its place.
  final void Function(AssistantScope scope, String clientMessageId, String text)
  showVoiceInput;
  final DateTime Function() now;

  /// `lightImpact` when connected or ended, `mediumImpact` on an error.
  final void Function({required bool strong}) haptic;
  final Future<void> Function(bool on) keepScreenOn;
  final SystemVoiceCall systemCall;
}

void _noVoiceInput(AssistantScope scope, String clientMessageId, String text) {}

void _haptic({required bool strong}) => unawaited(
  strong ? HapticFeedback.mediumImpact() : HapticFeedback.lightImpact(),
);

Future<void> _keepScreenOn(bool on) async {
  try {
    await WakelockPlus.toggle(enable: on);
  } catch (_) {
    // Not every platform can hold the screen on; the call does not care.
  }
}

final voiceCallDepsProvider = Provider<VoiceCallDeps>((ref) {
  final dio = ref.watch(apiDioProvider);
  return VoiceCallDeps(
    connector: VoiceConnector(dio),
    audio: DeviceCallAudio.new,
    permission: const DeviceMicPermission(),
    ensureAssistant: (scope) => AssistantApi(dio, scope).ensure(),
    showVoiceInput: (scope, clientMessageId, text) => ref
        .read(assistantControllerProvider(scope).notifier)
        .showVoiceInput(clientMessageId: clientMessageId, text: text),
    systemCall: ref.watch(systemVoiceCallProvider),
  );
});

/// The one place a call lives (4bb0d546:docs/VOICE_CALL_MOBILE.md §6). The page and
/// the call bar are two views of it; closing the page never ends the call.
/// Not auto-disposed, so a call outlives every screen.
final voiceCallControllerProvider =
    NotifierProvider<VoiceCallController, VoiceCallState>(
      VoiceCallController.new,
    );

/// End reasons that are not failures: the falling two-note tone and a light
/// tap. Everything else gets the error tone and a firmer one.
const _calmEnds = {VoiceEndReason.hangup, VoiceEndReason.limit};

class VoiceCallController extends Notifier<VoiceCallState> {
  // Timings from docs/VOICE_CALL_SPEC.md §5.6 and the mobile document §4.
  static const connectTimeout = Duration(seconds: 25);
  static const silenceLimit = Duration(seconds: 30);
  static const resumeRetryDelay = Duration(seconds: 2);
  static const hangUpGrace = Duration(seconds: 4);

  /// The closing phrase after `limit`, then `ended`, should take seconds.
  static const limitGrace = Duration(seconds: 15);

  /// After an end, how long a last `ended`/`cost` may still arrive.
  static const closeGrace = Duration(seconds: 2);

  static final _silence = Uint8List(uplinkPacketBytes);

  /// Microphone loudness for the orb; zero while muted or paused.
  final micLevel = ValueNotifier<double>(0);

  /// Loudness of what the assistant is saying.
  final outputLevel = ValueNotifier<double>(0);

  VoiceCallDeps? _depsForCall;
  int _generation = 0;
  AssistantScope? _scope;
  String? _viewedSessionId;
  CallAudio? _audio;
  VoiceSocket? _socket;
  StreamSubscription<CallAudioEvent>? _audioEvents;
  StreamSubscription<SystemVoiceAction>? _systemEvents;
  SystemVoiceCall? _systemCall;
  Timer? _connectTimer;
  Timer? _silenceTimer;
  Timer? _pauseTimer;
  Future<void> _pausing = Future.value();
  bool _resuming = false;
  bool _systemInterrupted = false;
  int _pauseEpoch = 0;
  Timer? _zeroTimer;
  Timer? _closingTimer;
  Timer? _graceTimer;
  VoiceSocket? _graceSocket;
  DateTime? _hungUpAt;
  bool _speakerChosen = false;
  bool _ensured = false;

  /// Read when needed, not at build: the call bar builds this controller on
  /// every screen, and most of them never dial.
  VoiceCallDeps get _deps =>
      _depsForCall ??= ref.read<VoiceCallDeps>(voiceCallDepsProvider);

  @override
  VoiceCallState build() {
    ref.onDispose(() {
      _generation++;
      _release();
      micLevel.dispose();
      outputLevel.dispose();
    });
    // Signing out or switching workspace ends the call: it belongs to the
    // user and workspace it was dialled in.
    ref.listen<AssistantScope?>(assistantScopeProvider, (_, next) {
      _viewedSessionId = null;
      if (state.active && next != _scope) unawaited(hangUp());
    });
    return const VoiceCallState();
  }

  bool _current(int generation) => generation == _generation;

  /// Current authorized UI location only; the server rechecks its ownership.
  void setViewedSession(String? sessionId) {
    if (_viewedSessionId == sessionId) return;
    _viewedSessionId = sessionId;
    if (state.status == VoiceCallStatus.connected) _socket?.sendView(sessionId);
  }

  /// Bind the call to one task's room, or leave it (the card's 盯现场 switch).
  void setRoom(String? taskId) {
    if (state.status == VoiceCallStatus.connected) _socket?.sendRoom(taskId);
  }

  void clearViewedSession(String sessionId) {
    if (_viewedSessionId == sessionId) setViewedSession(null);
  }

  /// Dials. The call page calls this when it opens on no call.
  Future<void> start() async {
    if (state.active) return;
    final generation = ++_generation;
    _depsForCall = ref.read(voiceCallDepsProvider);
    final scope = _scope = ref.read(assistantScopeProvider);
    _speakerChosen = false;
    _ensured = false;
    _hungUpAt = null;
    _systemInterrupted = false;
    _resuming = false;
    _pausing = Future.value();
    _pauseEpoch++;
    state = VoiceCallState(
      status: VoiceCallStatus.requestingMic,
      expanded: state.expanded,
    );
    if (scope == null) {
      _finish(
        VoiceEndReason.error,
        detailKey: 'voice:errors.assistantUnavailable',
      );
      return;
    }

    // 1. Microphone permission. The pre-permission page has explained it;
    //    this shows the system dialog when the answer is still open.
    var access = await _deps.permission.status().catchError(
      (Object _) => MicAccess.denied,
    );
    if (!_current(generation)) return;
    // A refusal answers at once without a dialog, so asking again costs
    // nothing — and a permission reset since then gets its dialog back.
    if (access != MicAccess.granted) {
      final granted = await _deps.permission.request().catchError(
        (Object _) => false,
      );
      if (!_current(generation)) return;
      access = granted ? MicAccess.granted : MicAccess.denied;
    }
    if (access != MicAccess.granted) {
      _finish(VoiceEndReason.micDenied);
      return;
    }

    // Start the microphone foreground service while Android is visible.
    // On iOS this waits for CallKit to activate the call's audio session.
    final systemCall = _systemCall = _deps.systemCall;
    _systemEvents = systemCall.actions.listen((action) {
      if (!_current(generation)) return;
      switch (action) {
        case SystemVoiceAction.end:
          if (state.dialling) {
            // An external cancel has no page button to navigate back. Keep
            // an ended state so the open page never becomes a blank idle orb.
            _finish(VoiceEndReason.hangup);
          } else {
            unawaited(hangUp());
          }
        case SystemVoiceAction.startFailed:
          _finish(
            VoiceEndReason.error,
            detailKey: 'voice:errors.backgroundStart',
          );
        case SystemVoiceAction.mute:
        case SystemVoiceAction.unmute:
          final muted = action == SystemVoiceAction.mute;
          if (state.live && state.muted != muted) toggleMute();
        case SystemVoiceAction.open:
          break; // The global host owns navigation.
        case SystemVoiceAction.interrupted:
          _systemInterrupted = true;
          _pause(VoicePauseCause.interruption);
        case SystemVoiceAction.resumed:
          _systemInterrupted = false;
          unawaited(_resume(VoicePauseCause.interruption));
      }
    });
    try {
      await systemCall.start();
    } catch (_) {
      if (_current(generation)) {
        _finish(
          VoiceEndReason.error,
          detailKey: 'voice:errors.backgroundStart',
        );
      }
      return;
    }
    if (!_current(generation)) return;

    // 2. Audio: session, player, microphone — before any network, so a
    //    busy microphone fails fast and the beeps come after the dialog.
    final audio = _audio = _deps.audio();
    _audioEvents = audio.events.listen(_onAudioEvent);
    audio.outputLevel.addListener(_copyOutputLevel);
    try {
      await audio.open(onPacket: _onPacket);
    } catch (error) {
      if (_current(generation)) {
        _finish(
          error is CallAudioFailure ? error.reason : VoiceEndReason.micBusy,
        );
      }
      return;
    }
    if (!_current(generation)) return;
    final external = await audio.externalOutput().catchError(
      (Object _) => false,
    );
    if (!_current(generation)) return;
    // Speaker unless a headset is on (mobile §4).
    await _route(speaker: !external);
    if (!_current(generation)) return;

    // 3. Ring until the provider is ready. The opening then streams while
    //    capture stays active, so it can be interrupted like any other reply.
    audio.startRinging();
    state = state.copyWith(status: VoiceCallStatus.connecting);
    _connectTimer = Timer(
      connectTimeout,
      () => _finish(
        VoiceEndReason.error,
        detailKey: 'voice:errors.connectFailed',
      ),
    );
    await _connect(generation, scope);
  }

  Future<void> _connect(int generation, AssistantScope scope) async {
    final VoiceSocket socket;
    try {
      socket = await _deps.connector.open(scope);
    } catch (_) {
      if (_current(generation)) {
        _finish(VoiceEndReason.error, detailKey: 'voice:errors.connectFailed');
      }
      return;
    }
    if (!_current(generation) || state.status != VoiceCallStatus.connecting) {
      socket.close();
      return;
    }
    _socket = socket;
    _watchSilence();
    socket.listen(
      onEvent: (event) => _onServerEvent(generation, event),
      onAudio: (audio) => _onServerAudio(generation, audio),
      onClosed: (code) => unawaited(_onClosed(generation, socket, code)),
    );
  }

  /// The red button, or cancel while dialling. The microphone and playback
  /// stop at once; the server's `ended` brings the duration and the cost.
  Future<void> hangUp() async {
    switch (state.status) {
      case VoiceCallStatus.idle:
      case VoiceCallStatus.ending:
      case VoiceCallStatus.ended:
        return;
      case VoiceCallStatus.requestingMic:
      case VoiceCallStatus.connecting:
        // Nothing was said or billed: drop the attempt without a summary.
        _generation++;
        _release();
        state = VoiceCallState(expanded: state.expanded);
      case VoiceCallStatus.connected:
      case VoiceCallStatus.paused:
        _hungUpAt = _deps.now();
        _cancelLiveTimers();
        micLevel.value = 0;
        state = state.copyWith(
          status: VoiceCallStatus.ending,
          endingReason: VoiceEndReason.hangup,
          pauseCause: null,
        );
        _socket?.sendStop();
        _endSystemCall();
        _deps.haptic(strong: false);
        _closeAudio(CallTone.ended);
        _closingTimer = Timer(
          hangUpGrace,
          () => _finish(VoiceEndReason.hangup),
        );
    }
  }

  void toggleMute() {
    if (!state.live) return;
    state = state.copyWith(muted: !state.muted);
    if (state.muted) micLevel.value = 0;
    unawaited(_systemCall?.setMuted(state.muted).catchError((Object _) {}));
  }

  /// A manual choice sticks: headsets coming and going no longer flip it.
  Future<void> toggleSpeaker() async {
    if (!state.live) return;
    _speakerChosen = true;
    await _route(speaker: !state.speakerOn);
  }

  /// The call sheet opened ([expanded]) or closed. Closing it on a finished
  /// call clears the call: the person has read the summary.
  void setExpanded(bool expanded) {
    if (!expanded && state.status == VoiceCallStatus.ended) {
      state = const VoiceCallState();
    } else if (state.expanded != expanded) {
      state = state.copyWith(expanded: expanded);
    }
  }

  /// The call bar's summary has been shown; back to no call.
  void dismissEnded() {
    if (state.status == VoiceCallStatus.ended) {
      state = VoiceCallState(expanded: state.expanded);
    }
  }

  /// "重新拨打" on the end panel.
  Future<void> redial() async {
    dismissEnded();
    await start();
  }

  Future<void> openMicSettings() => _deps.permission.openSettings();

  /// Whether the entry button should explain the microphone first.
  Future<MicAccess> micAccess() => _deps.permission.status().catchError(
    (Object _) => MicAccess.undetermined,
  );

  Future<bool> needsOverlayPermission() =>
      _deps.systemCall.needsOverlayPermission().catchError((Object _) => false);

  Future<bool> requestOverlayPermission() => _deps.systemCall
      .requestOverlayPermission()
      .catchError((Object _) => false);

  /// The call's clock, for the timer on screen (tests bring their own).
  DateTime now() => _deps.now();

  /// The screen stays on while the call page is up (mobile §4).
  Future<void> keepScreenOn(bool on) => _deps.keepScreenOn(on);

  // ---------------------------------------------------------------- socket

  void _onServerEvent(int generation, VoiceServerEvent event) {
    if (!_current(generation)) return;
    if (state.active) _watchSilence();
    final before = state;
    state = reduceVoiceEvent(before, event, now: _deps.now());
    switch (event) {
      case VoiceTurnEvent(:final turn)
          when turn.state == 'accepted' &&
              (turn.text ?? '').trim().isNotEmpty &&
              (turn.clientMessageId ?? '').isNotEmpty:
        final scope = _scope;
        if (scope != null && state.live) {
          _deps.showVoiceInput(scope, turn.clientMessageId!, turn.text!.trim());
        }
      case VoiceReadyEvent():
        if (before.status == VoiceCallStatus.connecting && state.live) {
          if (_viewedSessionId != null) _socket?.sendView(_viewedSessionId);
          _connectTimer?.cancel();
          _audio?.stopRinging();
          _deps.haptic(strong: false);
          unawaited(
            _systemCall?.connected(_deps.now()).catchError((Object _) {}),
          );
        }
      case VoicePlaybackClearEvent():
        _audio?.clearPlayback();
      case VoiceLimitEvent():
        // The closing phrase still plays; nothing more is sent up.
        _cancelLiveTimers();
        micLevel.value = 0;
        _closingTimer?.cancel();
        _closingTimer = Timer(limitGrace, () => _finish(VoiceEndReason.limit));
      default:
        break;
    }
    if (before.status != VoiceCallStatus.ended &&
        state.status == VoiceCallStatus.ended) {
      _settle();
    }
  }

  void _onServerAudio(int generation, Uint8List audio) {
    if (!_current(generation) || !state.active) return;
    _watchSilence();
    final closingPhrase =
        state.status == VoiceCallStatus.ending &&
        state.endingReason == VoiceEndReason.limit;
    if (state.status == VoiceCallStatus.connected || closingPhrase) {
      _audio?.play(audio);
    }
  }

  Future<void> _onClosed(int generation, VoiceSocket socket, int? code) async {
    if (!_current(generation) || !identical(_socket, socket)) return;
    _socket = null;
    if (!state.active) return;
    // No main conversation yet: create it and dial once more (§5.1).
    if (code == 4404 &&
        state.status == VoiceCallStatus.connecting &&
        !_ensured) {
      _ensured = true;
      final scope = _scope!;
      try {
        await _deps.ensureAssistant(scope);
      } catch (_) {
        // The second attempt says whether it worked.
      }
      if (!_current(generation) || state.status != VoiceCallStatus.connecting) {
        return;
      }
      await _connect(generation, scope);
      return;
    }
    final outcome = voiceCloseOutcome(code, state);
    _finish(outcome.reason, detailKey: outcome.detailKey);
  }

  void _watchSilence() {
    _silenceTimer?.cancel();
    _silenceTimer = Timer(silenceLimit, () => _finish(VoiceEndReason.network));
  }

  // ----------------------------------------------------------------- audio

  void _onPacket(Uint8List packet) {
    final socket = _socket;
    // Nothing goes up before `ready`, while paused, or once closing.
    if (socket == null || state.status != VoiceCallStatus.connected) return;
    if (state.muted) {
      socket.sendAudio(_silence);
      return;
    }
    micLevel.value = pcm16Level(packet);
    socket.sendAudio(packet);
  }

  void _copyOutputLevel() {
    final audio = _audio;
    if (audio != null) outputLevel.value = audio.outputLevel.value;
  }

  void _onAudioEvent(CallAudioEvent event) {
    switch (event) {
      case CallAudioPlayback(:final playing):
        if (state.active) state = state.copyWith(playing: playing);
      case CallAudioInterruption(begin: true):
        _pause(VoicePauseCause.interruption);
      case CallAudioInterruption(begin: false):
        unawaited(_resume(VoicePauseCause.interruption));
      case CallAudioRouteChange(:final external):
        // Headset in: speaker off; out: speaker on. Unless chosen by hand.
        if (state.live && !_speakerChosen) {
          unawaited(_route(speaker: !external));
        }
      case CallAudioMicLost():
        _finish(VoiceEndReason.micLost);
    }
  }

  Future<void> _route({required bool speaker}) async {
    state = state.copyWith(speakerOn: speaker);
    try {
      await _audio?.setSpeaker(speaker);
    } catch (_) {
      // The route stays where the system put it.
    }
  }

  /// A real audio interruption (phone call, Siri, another app). Merely
  /// backgrounding the app never pauses or ends a native call.
  void _pause(VoicePauseCause cause) {
    if (state.status == VoiceCallStatus.paused) {
      _pauseEpoch++;
      _pauseTimer?.cancel();
      return;
    }
    if (state.status != VoiceCallStatus.connected) return;
    _pauseEpoch++;
    state = state.copyWith(status: VoiceCallStatus.paused, pauseCause: cause);
    micLevel.value = 0;
    _pausing = (_audio?.pause() ?? Future.value()).catchError((Object _) {});
    _socket?.sendAudioState('paused');
    _zeroTimer?.cancel();
    _zeroTimer = Timer.periodic(
      const Duration(milliseconds: 100),
      (_) => _socket?.sendAudio(_silence),
    );
    _pauseTimer?.cancel();
  }

  /// Explicit recovery when another app did not return audio focus. CallKit
  /// remains authoritative while an actual system interruption is active.
  Future<void> resumeAudio() => _resume(VoicePauseCause.interruption);

  Future<void> _resume(VoicePauseCause cause, {int attempt = 0}) async {
    if (state.status != VoiceCallStatus.paused ||
        state.pauseCause != cause ||
        _systemInterrupted ||
        _resuming) {
      return;
    }
    _pauseTimer?.cancel();
    final generation = _generation;
    final epoch = _pauseEpoch;
    final audio = _audio;
    _resuming = true;
    bool resumed = false;
    try {
      await _pausing;
      if (!_current(generation) ||
          epoch != _pauseEpoch ||
          _systemInterrupted ||
          state.status != VoiceCallStatus.paused) {
        return;
      }
      resumed = await (audio?.resume() ?? Future.value(false)).catchError(
        (Object _) => false,
      );
    } finally {
      if (_current(generation)) _resuming = false;
    }
    if (!_current(generation) || state.status != VoiceCallStatus.paused) return;
    if (epoch != _pauseEpoch || _systemInterrupted) {
      if (resumed) {
        _pausing = (audio?.pause() ?? Future.value()).catchError((Object _) {});
      }
      return;
    }
    if (!resumed) {
      _socket?.sendAudioState('resume_failed');
      if (attempt < 3) {
        _pauseTimer = Timer(
          resumeRetryDelay,
          () => unawaited(_resume(cause, attempt: attempt + 1)),
        );
      }
      return;
    }
    _zeroTimer?.cancel();
    _pauseTimer?.cancel();
    state = state.copyWith(status: VoiceCallStatus.connected, pauseCause: null);
    _socket?.sendAudioState('resumed');
    // The interruption may have moved the route.
    await _route(speaker: state.speakerOn);
  }

  // ------------------------------------------------------------------- end

  /// Ends the call from this side (timeouts, close codes, local failures).
  void _finish(VoiceEndReason reason, {String? detailKey, String? message}) {
    if (!state.active) return;
    // Native permission/CallKit/audio futures may finish after the system has
    // rejected or cancelled startup. They must not reopen audio or a socket.
    if (state.dialling) _generation++;
    state = endVoiceCall(
      state,
      // A closing already under way (hang-up, exhausted credits) keeps its reason.
      state.endingReason ?? reason,
      now: _hungUpAt ?? _deps.now(),
      detailKey: detailKey,
      message: message,
    );
    _settle();
  }

  /// The call has just ended, whichever side ended it.
  void _settle() {
    _cancelLiveTimers();
    _closingTimer?.cancel();
    _endSystemCall();
    micLevel.value = 0;
    final reason = state.end?.reason;
    if (_audio != null) {
      final calm = _calmEnds.contains(reason);
      _deps.haptic(strong: !calm);
      _closeAudio(calm ? CallTone.ended : CallTone.error);
    }
    // A last `ended` or `cost` may follow an error; then let go.
    final socket = _socket;
    if (socket != null) {
      _closeGraceSocket();
      _graceSocket = socket;
      _graceTimer = Timer(closeGrace, _closeGraceSocket);
    }
  }

  void _closeGraceSocket() {
    _graceTimer?.cancel();
    _graceTimer = null;
    final socket = _graceSocket;
    _graceSocket = null;
    if (socket == null) return;
    socket.close();
    if (identical(_socket, socket)) _socket = null;
  }

  void _closeAudio(CallTone tone) {
    final audio = _audio;
    _audio = null;
    if (audio == null) return;
    audio.outputLevel.removeListener(_copyOutputLevel);
    outputLevel.value = 0;
    unawaited(_audioEvents?.cancel());
    _audioEvents = null;
    unawaited(audio.close(tone: tone).catchError((Object _) {}));
  }

  void _cancelLiveTimers() {
    _connectTimer?.cancel();
    _silenceTimer?.cancel();
    _pauseTimer?.cancel();
    _zeroTimer?.cancel();
  }

  void _endSystemCall() {
    unawaited(_systemEvents?.cancel());
    _systemEvents = null;
    final systemCall = _systemCall;
    _systemCall = null;
    unawaited(systemCall?.end().catchError((Object _) {}));
  }

  /// Lets go of everything at once, without tones (a cancelled dial, a
  /// disposed container).
  void _release() {
    _cancelLiveTimers();
    _closingTimer?.cancel();
    _closeGraceSocket();
    _endSystemCall();
    _socket?.close();
    _socket = null;
    final audio = _audio;
    _audio = null;
    if (audio != null) {
      audio.outputLevel.removeListener(_copyOutputLevel);
      unawaited(audio.close().catchError((Object _) {}));
    }
    unawaited(_audioEvents?.cancel());
    _audioEvents = null;
  }
}
