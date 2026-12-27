import 'dart:async';
import 'dart:convert';
import 'package:flutter/material.dart';
import 'api_client.dart';
import 'models.dart';
import 'theme.dart';
import 'workspace.dart' show ResultContent;

class AutomaticBoxPage extends StatefulWidget {
  const AutomaticBoxPage({
    required this.api,
    required this.filipino,
    required this.onExpired,
    required this.onSaved,
    this.active = true,
    super.key,
  });
  final ApiClient api;
  final bool filipino;
  final bool active;
  final VoidCallback onExpired, onSaved;
  @override
  State<AutomaticBoxPage> createState() => _AutomaticBoxPageState();
}

class _AutomaticBoxPageState extends State<AutomaticBoxPage>
    with WidgetsBindingObserver {
  final _address = TextEditingController();
  final _scroll = ScrollController();
  final _setup = ExpansibleController();
  Timer? _timer;
  BoxStatus? _status;
  int? _brightness;
  String? _error, _lastId;
  bool _busy = false, _polling = false, _unreachable = false, _active = true;
  int _generation = 0;
  String t(String en, String fil) => widget.filipino ? fil : en;
  @override
  void initState() {
    super.initState();
    WidgetsBinding.instance.addObserver(this);
    _poll();
  }

  @override
  void dispose() {
    _timer?.cancel();
    WidgetsBinding.instance.removeObserver(this);
    _address.dispose();
    _scroll.dispose();
    _setup.dispose();
    super.dispose();
  }

  @override
  void didChangeAppLifecycleState(AppLifecycleState state) {
    _active = state == AppLifecycleState.resumed;
    _timer?.cancel();
    if (_active) _poll();
  }

  void _accept(BoxStatus value) {
    if (_status == null) _address.text = value.cameraUrl;
    setState(() {
      _status = value;
      _unreachable = false;
    });
    if (value.result != null && value.result!.id != _lastId) {
      _lastId = value.result!.id;
      widget.onSaved();
      if (widget.active) {
        WidgetsBinding.instance.addPostFrameCallback((_) {
          if (mounted && _scroll.hasClients) _scroll.jumpTo(0);
        });
      }
    }
  }

  Future<void> _poll() async {
    if (_polling || !mounted || !_active) return;
    _polling = true;
    final generation = _generation;
    try {
      if (!_busy) {
        final value = await widget.api.boxStatus();
        if (mounted && generation == _generation) _accept(value);
      }
    } on Object catch (error) {
      if (mounted) {
        if (error is ApiFailure && error.status == 401) {
          widget.onExpired();
        } else {
          setState(() => _unreachable = true);
        }
      }
    } finally {
      _polling = false;
      if (mounted && _active) {
        _timer?.cancel();
        _timer = Timer(const Duration(milliseconds: 250), _poll);
      }
    }
  }

  Future<void> _change(String action, Map<String, Object> body) async {
    if (_busy) return;
    _generation++;
    setState(() {
      _busy = true;
      _error = null;
    });
    try {
      final value = await widget.api.boxAction(action, body);
      if (mounted) {
        _accept(value);
        if (action == 'reference') {
          _setup.collapse();
        }
      }
    } on Object catch (error) {
      if (mounted) {
        if (error is ApiFailure && error.status == 401) {
          widget.onExpired();
        } else {
          setState(() => _error = error.toString());
        }
      }
    } finally {
      if (mounted) setState(() => _busy = false);
    }
  }

  Future<void> _saveBrightness(int value) async {
    await _change('brightness', {'brightness': value});
    if (mounted) setState(() => _brightness = null);
  }

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context);
    final status = _status;
    final brightness = _brightness ?? status?.brightness ?? 100;
    final gain = brightness / 100;
    final rejected =
        status?.state == 'remove_egg' &&
        const ['REJECT', 'UNFERTILIZED'].contains(status?.result?.label);
    final (heading, hint) = _unreachable
        ? (
            t('Connection interrupted.', 'Naputol ang koneksyon.'),
            t(
              'Check the EggGrade IoT server. Reconnecting automatically.',
              'Suriin ang EggGrade IoT server. Kokonekta muli.',
            ),
          )
        : switch (rejected ? 'balut_unconfirmed' : status?.state) {
            'object_detected' => (
              t('Object detected.', 'May nakitang bagay.'),
              t(
                'The scanner could not verify an egg. Remove the object and place one balut in the holder.',
                'Hindi matiyak kung itlog ang nasa lalagyan. Alisin ang bagay at maglagay ng isang balut.',
              ),
            ),
            'balut_unconfirmed' => (
              t('Balut not confirmed.', 'Hindi matiyak kung balut.'),
              t(
                'Remove the sample. Check that you are using a developing duck egg.',
                'Alisin ang sampol. Tiyaking itlog ng pato na may nabubuong sisiw ang gagamitin.',
              ),
            ),
            'waiting' when status?.eggPresence == 'empty' => (
              t('No egg detected.', 'Walang nakitang itlog.'),
              t(
                'Place one balut in the lit holder.',
                'Maglagay ng isang balut sa lalagyang may ilaw.',
              ),
            ),
            'checking_empty' when status?.eggPresence == 'unknown' => (
              t('Checking the holder.', 'Sinusuri ang lalagyan.'),
              t(
                'Keep the holder centered and the light on.',
                'Igitna ang lalagyan at panatilihing bukas ang ilaw.',
              ),
            ),
            'checking_empty' => (
              t('Waiting for an empty view.', 'Hinihintay ang bakanteng kuha.'),
              t(
                'The camera has not matched the saved empty view. Remove the egg and keep your hands clear.',
                'Hindi pa tumutugma ang camera sa naka-save na bakanteng kuha. Alisin ang itlog at ilayo ang mga kamay.',
              ),
            ),
            'waiting' => (
              t('Ready for an egg.', 'Handa para sa itlog.'),
              t(
                'Box is empty. Place one egg and keep your hands clear.',
                'Bakante ang kahon. Maglagay ng isang itlog at ilayo ang mga kamay.',
              ),
            ),
            'settling' => (
              t('Checking the sample.', 'Sinusuri ang sampol.'),
              t(
                'Keep your hands clear of the holder.',
                'Ilayo ang mga kamay sa lalagyan.',
              ),
            ),
            'analyzing' => (
              t('Analyzing the sample.', 'Sinusuri ang sampol.'),
              t(
                'Your result saves automatically.',
                'Awtomatikong mase-save ang resulta.',
              ),
            ),
            'capturing_views' => (
              t('Checking the sample.', 'Sinusuri ang sampol.'),
              t(
                'Keep your hands clear until the result appears.',
                'Ilayo ang mga kamay hanggang lumabas ang resulta.',
              ),
            ),
            'remove_egg' => (
              t('Result saved.', 'Nai-save ang resulta.'),
              t(
                'Remove the egg before placing the next one.',
                'Alisin ang itlog bago ilagay ang susunod.',
              ),
            ),
            'recapture'
                when status?.result?.reasons.contains(
                      'UNFAMILIAR_APPEARANCE',
                    ) ==
                    true =>
              (
                t('Balut not confirmed.', 'Hindi matiyak kung balut.'),
                t(
                  'Check the sample and lighting before trying again.',
                  'Suriin ang sampol at ilaw bago ulitin.',
                ),
              ),
            'recapture' => (
              t('Another view needed.', 'Kailangan ng ibang kuha.'),
              t(
                'Remove the egg, adjust it, then place it again.',
                'Alisin, ayusin, at ilagay muli ang itlog.',
              ),
            ),
            'needs_reference' => (
              t('Start with an empty box.', 'Magsimula sa bakanteng kahon.'),
              t(
                'Remove the egg. Keep normal candling light on.',
                'Alisin ang itlog. Gamitin ang karaniwang ilaw.',
              ),
            ),
            'paused' => (
              t('Automatic mode paused.', 'Naka-pause ang awtomatikong mode.'),
              t(
                'Live view continues. Resume when the box is ready.',
                'Tuloy ang live na kuha. Ituloy ang pagsusuri kapag handa na ang kahon.',
              ),
            ),
            'offline' => (
              t('Camera disconnected.', 'Hindi konektado ang camera.'),
              t(
                'Check power and Wi-Fi. We’ll reconnect.',
                'Suriin ang kuryente at koneksyon ng camera. Kokonekta muli.',
              ),
            ),
            'error' => (
              t('Capture saved. Retrying…', 'Nai-save ang kuha. Inuulit…'),
              t(
                'Retrying the same capture without duplicate records.',
                'Inuulit ang parehong kuha nang walang dobleng tala.',
              ),
            ),
            'connecting' => (
              t('Finding your camera…', 'Hinahanap ang camera…'),
              t(
                'Keep the box powered on.',
                'Panatilihing nakabukas ang kahon.',
              ),
            ),
            null => (
              t('Connecting…', 'Kumokonekta…'),
              t(
                'Opening the box workspace.',
                'Binubuksan ang workspace ng kahon.',
              ),
            ),
            _ => (
              t('Connect your box.', 'Ikonekta ang kahon.'),
              t(
                'Set up the camera once. Then place an egg.',
                'I-setup ang camera. Ilagay ang itlog pagkatapos.',
              ),
            ),
          };
    final scene = Container(
      width: double.infinity,
      decoration: BoxDecoration(
        color: ink,
        borderRadius: BorderRadius.circular(12),
      ),
      clipBehavior: Clip.antiAlias,
      child: Column(
        children: [
          Padding(
            padding: const EdgeInsets.symmetric(horizontal: 16, vertical: 14),
            child: Row(
              children: [
                const Icon(Icons.camera_alt_outlined, size: 18, color: paper),
                const SizedBox(width: 8),
                Expanded(
                  child: Text(
                    status?.connected == true && !_unreachable
                        ? t('Live camera view', 'Live na kuha ng camera')
                        : t('Camera view', 'Tanaw ng camera'),
                    style: theme.textTheme.bodySmall!.copyWith(color: paper),
                  ),
                ),
              ],
            ),
          ),
          AspectRatio(
            aspectRatio: 4 / 3,
            child: status?.preview != null
                ? ColorFiltered(
                    colorFilter: ColorFilter.matrix([
                      gain,
                      0,
                      0,
                      0,
                      0,
                      0,
                      gain,
                      0,
                      0,
                      0,
                      0,
                      0,
                      gain,
                      0,
                      0,
                      0,
                      0,
                      0,
                      1,
                      0,
                    ]),
                    child: Image.memory(
                      base64Decode(status!.preview!),
                      gaplessPlayback: true,
                      fit: BoxFit.contain,
                      errorBuilder: (_, _, _) => const Icon(
                        Icons.broken_image_outlined,
                        size: 40,
                        color: paper,
                      ),
                    ),
                  )
                : const Center(
                    child: Icon(
                      Icons.camera_alt_outlined,
                      size: 40,
                      color: paper,
                    ),
                  ),
          ),
          if (status?.connected == true && status?.brightness != null)
            Padding(
              padding: const EdgeInsets.symmetric(horizontal: 16),
              child: Column(
                children: [
                  Row(
                    children: [
                      Expanded(
                        child: Text(
                          "${t('Camera brightness', 'Liwanag ng camera')} · $brightness%",
                          style: theme.textTheme.bodySmall!.copyWith(
                            color: paper,
                          ),
                        ),
                      ),
                      TextButton(
                        style: TextButton.styleFrom(
                          foregroundColor: paper,
                          disabledForegroundColor: Colors.white54,
                        ),
                        onPressed: _busy || _unreachable || brightness == 100
                            ? null
                            : () => _saveBrightness(100),
                        child: Text(t('Reset', 'Ibalik')),
                      ),
                    ],
                  ),
                  Semantics(
                    label: t('Camera brightness', 'Liwanag ng camera'),
                    child: Slider(
                      min: 70,
                      max: 130,
                      divisions: 60,
                      activeColor: paper,
                      inactiveColor: Colors.white38,
                      value: brightness.toDouble(),
                      semanticFormatterCallback: (value) => '${value.round()}%',
                      onChanged: _busy || _unreachable
                          ? null
                          : (value) =>
                                setState(() => _brightness = value.round()),
                      onChangeEnd: (value) => _saveBrightness(value.round()),
                    ),
                  ),
                ],
              ),
            ),
        ],
      ),
    );
    final live = Column(
      crossAxisAlignment: CrossAxisAlignment.stretch,
      children: [
        Semantics(
          liveRegion: true,
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.start,
            children: [
              Text(heading, style: theme.textTheme.headlineMedium),
              const SizedBox(height: 16),
              Text(hint),
            ],
          ),
        ),
        if (status?.state == 'analyzing')
          const Padding(
            padding: EdgeInsets.only(top: 20),
            child: LinearProgressIndicator(),
          ),
        if (status?.result != null &&
            const ['remove_egg', 'recapture'].contains(status?.state)) ...[
          const Divider(height: 40),
          Text(
            t('Latest saved result', 'Huling nai-save na resulta'),
            style: theme.textTheme.bodySmall,
          ),
          const SizedBox(height: 20),
          ResultContent(
            prediction: status!.result!,
            filipino: widget.filipino,
            onNext: null,
          ),
        ],
      ],
    );
    return SingleChildScrollView(
      controller: _scroll,
      padding: const EdgeInsets.fromLTRB(24, 24, 24, 32),
      child: Center(
        child: ConstrainedBox(
          constraints: const BoxConstraints(maxWidth: 1160),
          child: Column(
            crossAxisAlignment: CrossAxisAlignment.stretch,
            children: [
              Row(
                children: [
                  Icon(
                    Icons.sensors,
                    size: 18,
                    color: theme.colorScheme.secondary,
                  ),
                  const SizedBox(width: 8),
                  Expanded(
                    child: Text(
                      status?.connected == true && !_unreachable
                          ? t('Camera connected', 'Konektado ang camera')
                          : t(
                              'Camera not connected',
                              'Hindi konektado ang camera',
                            ),
                      style: theme.textTheme.bodySmall,
                    ),
                  ),
                  if (status?.calibrated == true)
                    TextButton(
                      onPressed: _busy
                          ? null
                          : () => _change('enabled', {
                              'enabled': !status!.enabled,
                            }),
                      child: Text(
                        status!.enabled
                            ? t('Pause', 'I-pause')
                            : t('Resume', 'Ituloy'),
                      ),
                    ),
                ],
              ),
              const Divider(height: 32),
              LayoutBuilder(
                builder: (context, constraints) => constraints.maxWidth >= 760
                    ? Row(
                        crossAxisAlignment: CrossAxisAlignment.start,
                        children: [
                          Expanded(child: scene),
                          const SizedBox(width: 40),
                          Expanded(child: live),
                        ],
                      )
                    : Column(
                        crossAxisAlignment: CrossAxisAlignment.stretch,
                        children: [live, const SizedBox(height: 24), scene],
                      ),
              ),
              if (_error != null) Notice(_error!),
              const Divider(height: 40),
              ExpansionTile(
                controller: _setup,
                leading: const Icon(Icons.tune, size: 18),
                title: Text(t('Box setup', 'Setup ng kahon')),
                children: [
                  const SizedBox(height: 12),
                  TextField(
                    controller: _address,
                    enabled: !_busy,
                    keyboardType: TextInputType.url,
                    autocorrect: false,
                    decoration: InputDecoration(
                      labelText: t('Camera address', 'Address ng camera'),
                      hintText: 'http://192.168.1.50',
                    ),
                  ),
                  const SizedBox(height: 12),
                  OutlinedButton(
                    onPressed: _busy
                        ? null
                        : () => _change('connect', {
                            'cameraUrl': _address.text.trim(),
                          }),
                    child: Text(
                      _busy
                          ? t('Please wait…', 'Sandali…')
                          : t('Connect camera', 'Ikonekta ang camera'),
                    ),
                  ),
                  const SizedBox(height: 12),
                  Text(
                    t(
                      'Use the camera address provided during box setup.',
                      'Gamitin ang address ng camera na ibinigay sa setup ng kahon.',
                    ),
                    style: theme.textTheme.bodySmall,
                  ),
                  if (status?.cameraUrl.isNotEmpty == true) ...[
                    const SizedBox(height: 20),
                    Text(
                      t(
                        'Remove the egg. Keep normal candling light on, then confirm below.',
                        'Alisin ang itlog. Panatilihing bukas ang karaniwang ilaw, saka kumpirmahin sa ibaba.',
                      ),
                    ),
                    const SizedBox(height: 12),
                    FilledButton(
                      onPressed:
                          _busy ||
                              status?.connected != true ||
                              status?.state == 'calibrating'
                          ? null
                          : () =>
                                _change('reference', {'emptyConfirmed': true}),
                      child: Text(
                        t(
                          'Box is empty — start',
                          'Bakante ang kahon — simulan',
                        ),
                      ),
                    ),
                  ],
                  const SizedBox(height: 16),
                  Text(
                    t(
                      'Save the empty view once. We recognize it after reconnecting and between eggs. Save again if camera position or lighting changes. This uses image comparison, not an egg-presence sensor.',
                      'I-save nang isang beses ang bakanteng kuha. Makikilala ito sa muling pagkonekta at pagkatapos alisin ang itlog. I-save muli kapag nagbago ang posisyon ng camera o ilaw. Paghahambing ng larawan ito, hindi sensor ng itlog.',
                    ),
                    style: theme.textTheme.bodySmall,
                  ),
                ],
              ),
              const Divider(height: 40),
              Text(
                t(
                  'Appearance only · Not a food-safety assessment',
                  'Batay sa hitsura · Hindi pagsusuri ng kaligtasan ng pagkain',
                ),
                style: theme.textTheme.bodySmall,
              ),
            ],
          ),
        ),
      ),
    );
  }
}
