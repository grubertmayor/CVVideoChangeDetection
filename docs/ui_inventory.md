# Інвентар інтерфейсу app.py (S10 U0)

Згенеровано: `python tools/dump_ui_tree.py --inventory --output docs/ui_inventory.md`. Кожен інтерактивний елемент сьогоднішнього вікна: що він робить і куди переходить за планом S10.

| Сторінка | Тип | Атрибут | Ключ налаштування | Текст | Що робить | Нове місце |
| --- | --- | --- | --- | --- | --- | --- |
| ip | QLineEdit | rtsp_url | rtsp_url | rtsp://адреса-камери:554/потік | RTSP URL for this session (not saved) | Робот → Профіль → камери (HD URL); U3 |
| ip | QCheckBox | hud_kbps |  | Показувати кбіт/с на відео · NEW | S10 U3: video kbit/s on the HUD (display only) | Налаштування → Відео → «Показувати кбіт/с» |
| ip | QLineEdit | rtsp_sub_url |  | rtsp://адреса-камери:554/під-потік | sub-stream URL for «слабкий зв'язок» (not saved) | Робот → Профіль → камери (SD URL); U3 |
| ip | QComboBox | rtsp_transport | rtsp_transport | TCP / UDP | rtsp_transport TCP / UDP (strict) | Налаштування → Відео; транспорт камери в профілі (U3) |
| ip | QComboBox | capture_backend | capture_backend | PyAV · NEW / FFmpeg / GStreamer · NEW | capture_backend PyAV / FFmpeg / GStreamer | Налаштування → Відео |
| ip | NoWheelDoubleSpinBox | rtsp_open_timeout | rtsp_open_timeout_s |  | rtsp_open_timeout_s: Таймаут відкриття RTSP (с) | Налаштування → Відео |
| ip | NoWheelSpinBox | rtsp_stall_timeout | rtsp_stall_timeout_ms |  | rtsp_stall_timeout_ms: RTSP: таймаут зависання (мс) | Налаштування → Відео |
| ip | NoWheelDoubleSpinBox | rtsp_backoff | rtsp_reconnect_backoff_max_s |  | rtsp_reconnect_backoff_max_s: RTSP: макс. пауза між спробами (с) | Налаштування → Відео |
| ip | NoWheelSpinBox | rtsp_latency_guard | rtsp_latency_guard_ms |  | rtsp_latency_guard_ms: RTSP: поріг відставання потоку (мс) | Налаштування → Відео |
| ip | NoWheelDoubleSpinBox | rtsp_catchup | rtsp_catchup_timeout_s |  | rtsp_catchup_timeout_s: RTSP: час на наздоганяння (с) | Налаштування → Відео |
| ip | QCheckBox | rtsp_gap_hold | rtsp_gap_hold |  | rtsp_gap_hold: PyAV: пропущений кадр = чекати ключовий | Налаштування → Відео |
| ip | NoWheelSpinBox | srt_latency | srt_latency_ms |  | srt_latency_ms: SRT: затримка буфера (мс) | Налаштування → Відео |
| ip | NoWheelSpinBox | rtsp_udp_buffer | rtsp_udp_buffer_kb |  | rtsp_udp_buffer_kb: RTSP: буфер прийому UDP (КБ) | Налаштування → Відео |
| ip | NoWheelSpinBox | gst_latency | gst_latency_ms |  | gst_latency_ms: GStreamer: джитер-буфер (мс) | Налаштування → Відео |
| ip | QComboBox | gst_decoder | gst_decoder | авто / апаратний / програмний | gst_decoder: GStreamer: декодер | Налаштування → Відео |
| ip | QCheckBox | gst_drop_on_latency | gst_drop_on_latency |  | gst_drop_on_latency: GStreamer: відкидати запізнілі пакети | Налаштування → Відео |
| ip | QCheckBox | gst_retransmission | gst_retransmission |  | gst_retransmission: GStreamer: повтор втрачених пакетів (RTX, UDP) | Налаштування → Відео |
| ip | QPushButton | connect_rtsp_button |  | Підключити IP-камеру | open the RTSP stream | Керування → «Підключити відео» (U3/U4) |
| configuration | QPushButton | change_setup_button |  | Змінити джерело / алгоритм | back to the start form (source / algorithm) | Стартове вікно; у IP-режимі — профіль у верхній панелі |
| configuration | NoWheelSpinBox | camera_index |  |  | webcam device index | Класичне вікно (веб-камера), без змін |
| configuration | QPushButton | connect_camera_button |  | Підключити веб-камеру | open the webcam | Класичне вікно (веб-камера), без змін |
| configuration | QPushButton | open_video_button |  | Відкрити відеофайл | choose and open a video file | Класичне вікно (відеофайл), без змін |
| configuration | QPushButton | start_detection_button |  | Увімкнути детекцію | enable detection (warm-up, then detecting) | Детектор → увімкнути; верхня панель «Детекція» |
| configuration | QPushButton | stop_detection_button |  | Вимкнути детекцію | disable detection | Детектор → вимкнути |
| configuration | QPushButton | pause_button |  | Пауза обробки відео | pause / resume a video file | Класичне вікно (відеофайл); Детектор → пауза |
| configuration | QPushButton | ignore_mask_button |  | Показати / сховати зони | show / hide ROI ignore zones | Детектор → ROI |
| configuration | QPushButton | clear_masks_button |  | Очистити зони | clear all ROI ignore zones | Детектор → ROI |
| configuration | QPushButton | apply_roi_button |  | Ігнорувати вибрані зони | apply the drawn ROI zones to detection | Детектор → ROI |
| configuration | QPushButton | confirm_change_button |  | Підтвердити зміну (вимкнути тривогу) | confirm the change: silence the alarm | Детектор → тривога; верхня панель |
| configuration | QPushButton | stop_source_button |  | Зупинити джерело | stop the source (capture + detection) | Керування → «Відключити відео» |
| configuration | QPushButton | reset_parameters_button |  | Скинути параметри до типових | reset all parameters to defaults | Детектор → «Скинути все» |
| configuration | QPushButton | save_parameters_button |  | Зберегти параметри у файл | save parameters to a JSON file | Детектор → «Зберегти у файл» |
| configuration | QPushButton | load_parameters_button |  | Завантажити параметри з файлу | load parameters from a JSON file | Детектор → «Завантажити з файлу» |
| configuration | QLineEdit | output_path |  | output.avi | annotated AVI output path (video files) | Налаштування → Вивід (відеофайл) |
| configuration | QPushButton | output_browse_button |  | Огляд… | choose the AVI output path | Налаштування → Вивід (відеофайл) |
| configuration | QComboBox | preset_combo |  | SuBSENSE — день / SuBSENSE — ніч / GSOC — день / GSOC — ніч | optimal preset for the algorithm (day / night ...) | Детектор → пресет |
| configuration | QPushButton | reset_optimal_button |  | Скинути до оптимальних | reset to the optimal preset | Детектор → «Скинути до оптимальних» |
| configuration | QPushButton |  |  | Скинути розділ | reset one parameter section to defaults | Детектор → «Скинути розділ» |
| configuration | QCheckBox | corruption_filter_enabled | corruption_filter_enabled |  | corruption_filter_enabled: Фільтр битих кадрів | Детектор → Перевірка битих кадрів |
| configuration | NoWheelDoubleSpinBox | corruption_laplacian_ratio | corruption_laplacian_ratio |  | corruption_laplacian_ratio: Різкість: частка від норми | Детектор → Перевірка битих кадрів |
| configuration | NoWheelDoubleSpinBox | corruption_gradient_ratio | corruption_gradient_ratio |  | corruption_gradient_ratio: Контури: частка від норми | Детектор → Перевірка битих кадрів |
| configuration | NoWheelDoubleSpinBox | corruption_smear_share | corruption_smear_share |  | corruption_smear_share: Розмазані смуги: частка | Детектор → Перевірка битих кадрів |
| configuration | NoWheelDoubleSpinBox | corruption_changed_fraction | corruption_changed_fraction |  | corruption_changed_fraction: Змінені пікселі: частка | Детектор → Перевірка битих кадрів |
| configuration | NoWheelDoubleSpinBox | corruption_uniform_ratio | corruption_uniform_ratio |  | corruption_uniform_ratio: Однорідний кадр: частка контрасту | Детектор → Перевірка битих кадрів |
| configuration | NoWheelSpinBox | corruption_valve_frames | corruption_valve_frames |  | corruption_valve_frames: Запобіжник: кадрів поспіль | Детектор → Перевірка битих кадрів |
| configuration | QPushButton |  |  | Скинути розділ | reset one parameter section to defaults | Детектор → «Скинути розділ» |
| configuration | QCheckBox | wind_stabilization | wind_stabilization |  | wind_stabilization: Стабілізація від коливань | Детектор → Стабілізація та захист від засвітлення |
| configuration | NoWheelDoubleSpinBox | stabilization_min_shift_px | stabilization_min_shift_px |  | stabilization_min_shift_px: Стабілізація: мінімальний зсув | Детектор → Стабілізація та захист від засвітлення |
| configuration | NoWheelDoubleSpinBox | stabilization_max_shift_pct | stabilization_max_shift_pct |  | stabilization_max_shift_pct: Стабілізація: максимальний зсув | Детектор → Стабілізація та захист від засвітлення |
| configuration | NoWheelDoubleSpinBox | stabilization_min_response | stabilization_min_response |  | stabilization_min_response: Стабілізація: мінімальна впевненість | Детектор → Стабілізація та захист від засвітлення |
| configuration | NoWheelDoubleSpinBox | stabilization_reference_ema | stabilization_reference_ema |  | stabilization_reference_ema: Стабілізація: швидкість оновлення еталона | Детектор → Стабілізація та захист від засвітлення |
| configuration | NoWheelSpinBox | stabilization_rereference_frames | stabilization_rereference_frames |  | stabilization_rereference_frames: Стабілізація: кадрів до нового еталона | Детектор → Стабілізація та захист від засвітлення |
| configuration | QCheckBox | exposure_guard_enabled | exposure_guard_enabled |  | exposure_guard_enabled: Захист від зміни експозиції | Детектор → Стабілізація та захист від засвітлення |
| configuration | NoWheelDoubleSpinBox | exposure_jump_threshold_pct | exposure_jump_threshold_pct |  | exposure_jump_threshold_pct: Засвітлення: поріг стрибка | Детектор → Стабілізація та захист від засвітлення |
| configuration | NoWheelDoubleSpinBox | exposure_ema_rate | exposure_ema_rate |  | exposure_ema_rate: Засвітлення: швидкість базової яскравості | Детектор → Стабілізація та захист від засвітлення |
| configuration | NoWheelSpinBox | exposure_warmup_frames | exposure_warmup_frames |  | exposure_warmup_frames: Засвітлення: прогрівання після стрибка | Детектор → Стабілізація та захист від засвітлення |
| configuration | QPushButton |  |  | Скинути розділ | reset one parameter section to defaults | Детектор → «Скинути розділ» |
| configuration | NoWheelSpinBox | preprocessing_blur_size | preprocessing_blur_size |  | preprocessing_blur_size: Розмір розмиття | Детектор → Попередня обробка |
| configuration | QPushButton |  |  | Скинути розділ | reset one parameter section to defaults | Детектор → «Скинути розділ» |
| configuration | NoWheelSpinBox | warmup_frames | warmup_frames |  | warmup_frames: Кадрів прогрівання | Детектор → Алгоритм фону |
| configuration | NoWheelSpinBox | mog2_history | mog2_history |  | mog2_history: MOG2: історія | Детектор → Алгоритм фону |
| configuration | NoWheelSpinBox | mog2_mixtures | mog2_mixtures |  | mog2_mixtures: MOG2: компоненти | Детектор → Алгоритм фону |
| configuration | NoWheelDoubleSpinBox | mog2_background_ratio | mog2_background_ratio |  | mog2_background_ratio: MOG2: частка фону | Детектор → Алгоритм фону |
| configuration | NoWheelDoubleSpinBox | mog2_var_threshold | mog2_var_threshold |  | mog2_var_threshold: MOG2: поріг дисперсії | Детектор → Алгоритм фону |
| configuration | NoWheelDoubleSpinBox | mog2_var_threshold_gen | mog2_var_threshold_gen |  | mog2_var_threshold_gen: MOG2: генерація фону | Детектор → Алгоритм фону |
| configuration | NoWheelDoubleSpinBox | mog2_var_init | mog2_var_init |  | mog2_var_init: MOG2: початкова дисперсія | Детектор → Алгоритм фону |
| configuration | NoWheelDoubleSpinBox | mog2_var_min | mog2_var_min |  | mog2_var_min: MOG2: мінімальна дисперсія | Детектор → Алгоритм фону |
| configuration | NoWheelDoubleSpinBox | mog2_var_max | mog2_var_max |  | mog2_var_max: MOG2: максимальна дисперсія | Детектор → Алгоритм фону |
| configuration | NoWheelDoubleSpinBox | mog2_complexity_reduction | mog2_complexity_reduction |  | mog2_complexity_reduction: MOG2: зменшення складності | Детектор → Алгоритм фону |
| configuration | QCheckBox | mog2_detect_shadows | mog2_detect_shadows |  | mog2_detect_shadows: MOG2: знаходити тіні | Детектор → Алгоритм фону |
| configuration | NoWheelSpinBox | mog2_shadow_value | mog2_shadow_value |  | mog2_shadow_value: MOG2: значення тіні | Детектор → Алгоритм фону |
| configuration | NoWheelDoubleSpinBox | mog2_shadow_threshold | mog2_shadow_threshold |  | mog2_shadow_threshold: MOG2: поріг тіні | Детектор → Алгоритм фону |
| configuration | NoWheelDoubleSpinBox | mog2_learning_rate | mog2_learning_rate |  | mog2_learning_rate: MOG2: швидкість навчання | Детектор → Алгоритм фону |
| configuration | QComboBox | gsoc_motion_compensation | gsoc_motion_compensation | немає / Лукас–Канаде | gsoc_motion_compensation: GSOC: компенсація руху | Детектор → Алгоритм фону |
| configuration | NoWheelSpinBox | gsoc_samples | gsoc_samples |  | gsoc_samples: GSOC: зразки | Детектор → Алгоритм фону |
| configuration | NoWheelDoubleSpinBox | gsoc_replace_rate | gsoc_replace_rate |  | gsoc_replace_rate: GSOC: частота заміни | Детектор → Алгоритм фону |
| configuration | NoWheelDoubleSpinBox | gsoc_propagation_rate | gsoc_propagation_rate |  | gsoc_propagation_rate: GSOC: швидкість поширення | Детектор → Алгоритм фону |
| configuration | NoWheelSpinBox | gsoc_hits_threshold | gsoc_hits_threshold |  | gsoc_hits_threshold: GSOC: поріг хітів | Детектор → Алгоритм фону |
| configuration | NoWheelDoubleSpinBox | gsoc_alpha | gsoc_alpha |  | gsoc_alpha: GSOC: alpha | Детектор → Алгоритм фону |
| configuration | NoWheelDoubleSpinBox | gsoc_beta | gsoc_beta |  | gsoc_beta: GSOC: beta | Детектор → Алгоритм фону |
| configuration | NoWheelDoubleSpinBox | gsoc_blinking_suppression_decay | gsoc_blinking_suppression_decay |  | gsoc_blinking_suppression_decay: GSOC: затухання мерехтіння | Детектор → Алгоритм фону |
| configuration | NoWheelDoubleSpinBox | gsoc_blinking_suppression_multiplier | gsoc_blinking_suppression_multiplier |  | gsoc_blinking_suppression_multiplier: GSOC: множник мерехтіння | Детектор → Алгоритм фону |
| configuration | NoWheelDoubleSpinBox | gsoc_noise_removal_background | gsoc_noise_removal_background |  | gsoc_noise_removal_background: GSOC: шум фону | Детектор → Алгоритм фону |
| configuration | NoWheelDoubleSpinBox | gsoc_noise_removal_foreground | gsoc_noise_removal_foreground |  | gsoc_noise_removal_foreground: GSOC: шум переднього плану | Детектор → Алгоритм фону |
| configuration | NoWheelDoubleSpinBox | gsoc_learning_rate | gsoc_learning_rate |  | gsoc_learning_rate: GSOC: швидкість навчання | Детектор → Алгоритм фону |
| configuration | NoWheelDoubleSpinBox | subsense_rel_lbsp_threshold | subsense_rel_lbsp_threshold |  | subsense_rel_lbsp_threshold: SuBSENSE: LBSP | Детектор → Алгоритм фону |
| configuration | NoWheelSpinBox | subsense_desc_dist_threshold_offset | subsense_desc_dist_threshold_offset |  | subsense_desc_dist_threshold_offset: SuBSENSE: зсув дескриптора | Детектор → Алгоритм фону |
| configuration | NoWheelSpinBox | subsense_min_color_dist_threshold | subsense_min_color_dist_threshold |  | subsense_min_color_dist_threshold: SuBSENSE: колірна відстань | Детектор → Алгоритм фону |
| configuration | NoWheelSpinBox | subsense_bg_samples | subsense_bg_samples |  | subsense_bg_samples: SuBSENSE: зразки фону | Детектор → Алгоритм фону |
| configuration | NoWheelSpinBox | subsense_required_bg_samples | subsense_required_bg_samples |  | subsense_required_bg_samples: SuBSENSE: потрібні зразки | Детектор → Алгоритм фону |
| configuration | NoWheelSpinBox | subsense_samples_for_moving_avgs | subsense_samples_for_moving_avgs |  | subsense_samples_for_moving_avgs: SuBSENSE: ковзні середні | Детектор → Алгоритм фону |
| configuration | QCheckBox | subsense_color_input | subsense_color_input |  | subsense_color_input: SuBSENSE: кольоровий вхід | Детектор → Алгоритм фону |
| configuration | QPushButton |  |  | Скинути розділ | reset one parameter section to defaults | Детектор → «Скинути розділ» |
| configuration | NoWheelSpinBox | morph_open_size | morph_open_size |  | morph_open_size: Морфологія: відкриття | Детектор → Морфологія |
| configuration | NoWheelSpinBox | morph_close_size | morph_close_size |  | morph_close_size: Морфологія: закриття | Детектор → Морфологія |
| configuration | QPushButton |  |  | Скинути розділ | reset one parameter section to defaults | Детектор → «Скинути розділ» |
| configuration | NoWheelSpinBox | min_area_px | min_area_px |  | min_area_px: Мінімальна площа | Детектор → Фільтри блобів |
| configuration | NoWheelSpinBox | blob_merge_distance | blob_merge_distance |  | blob_merge_distance: Відстань злиття блобів | Детектор → Фільтри блобів |
| configuration | NoWheelSpinBox | max_area | max_area |  | max_area: Максимальна площа | Детектор → Фільтри блобів |
| configuration | NoWheelDoubleSpinBox | fill_ratio | fill_ratio |  | fill_ratio: Коефіцієнт заповнення | Детектор → Фільтри блобів |
| configuration | QPushButton |  |  | Скинути розділ | reset one parameter section to defaults | Детектор → «Скинути розділ» |
| configuration | QComboBox | tracker_type | tracker_type | простий / OC-SORT | tracker_type: Тип трекера | Детектор → Трекінг |
| configuration | NoWheelDoubleSpinBox | tracker_iou_threshold | tracker_iou_threshold |  | tracker_iou_threshold: Трекер: IoU | Детектор → Трекінг |
| configuration | NoWheelDoubleSpinBox | tracker_ioumin_threshold | tracker_ioumin_threshold |  | tracker_ioumin_threshold: Трекер: мінімальний IoU | Детектор → Трекінг |
| configuration | NoWheelSpinBox | tracker_confirm_n | tracker_confirm_n |  | tracker_confirm_n: Трекер: підтвердження N | Детектор → Трекінг |
| configuration | NoWheelSpinBox | tracker_confirm_m | tracker_confirm_m |  | tracker_confirm_m: Трекер: підтвердження M | Детектор → Трекінг |
| configuration | NoWheelDoubleSpinBox | tracker_center_gate | tracker_center_gate |  | tracker_center_gate: Трекер: центр-гейт | Детектор → Трекінг |
| configuration | NoWheelDoubleSpinBox | tracker_min_displacement_bodies | tracker_min_displacement_bodies |  | tracker_min_displacement_bodies: Трекер: мін. зсув (довжини тіла) | Детектор → Трекінг |
| configuration | NoWheelDoubleSpinBox | tracker_t_stat_min | tracker_t_stat_min |  | tracker_t_stat_min: Трекер: t-статистика руху | Детектор → Трекінг |
| configuration | NoWheelDoubleSpinBox | tracker_straightness_min | tracker_straightness_min |  | tracker_straightness_min: Трекер: прямолінійність | Детектор → Трекінг |
| configuration | NoWheelSpinBox | tracker_stat_window_min | tracker_stat_window_min |  | tracker_stat_window_min: Трекер: мін. вікно статистики | Детектор → Трекінг |
| configuration | NoWheelSpinBox | tracker_stat_window_max | tracker_stat_window_max |  | tracker_stat_window_max: Трекер: макс. вікно статистики | Детектор → Трекінг |
| configuration | NoWheelDoubleSpinBox | tracker_sigma_floor_px | tracker_sigma_floor_px |  | tracker_sigma_floor_px: Трекер: мінімальний шум | Детектор → Трекінг |
| configuration | NoWheelDoubleSpinBox | tracker_min_size_growth | tracker_min_size_growth |  | tracker_min_size_growth: Трекер: мін. ріст розміру | Детектор → Трекінг |
| configuration | NoWheelDoubleSpinBox | tracker_size_growth_cv | tracker_size_growth_cv |  | tracker_size_growth_cv: Трекер: CV росту розміру | Детектор → Трекінг |
| configuration | NoWheelDoubleSpinBox | tracker_stillness_bodies | tracker_stillness_bodies |  | tracker_stillness_bodies: Трекер: нерухомість центру | Детектор → Трекінг |
| configuration | NoWheelDoubleSpinBox | tracker_max_step_bodies | tracker_max_step_bodies |  | tracker_max_step_bodies: Трекер: макс. крок (тіла) | Детектор → Трекінг |
| configuration | NoWheelSpinBox | tracker_max_age | tracker_max_age |  | tracker_max_age: Трекер: час життя | Детектор → Трекінг |
| configuration | NoWheelSpinBox | tracker_identity_reuse_frames | tracker_identity_reuse_frames |  | tracker_identity_reuse_frames: Трекер: повторне використання ідентичності | Детектор → Трекінг |
| configuration | NoWheelDoubleSpinBox | ocsort_det_thresh | ocsort_det_thresh |  | ocsort_det_thresh: OC-SORT: поріг детекції | Детектор → Трекінг |
| configuration | NoWheelSpinBox | ocsort_min_hits | ocsort_min_hits |  | ocsort_min_hits: OC-SORT: мінімум хітів | Детектор → Трекінг |
| configuration | NoWheelDoubleSpinBox | ocsort_iou_threshold | ocsort_iou_threshold |  | ocsort_iou_threshold: OC-SORT: IoU | Детектор → Трекінг |
| configuration | NoWheelDoubleSpinBox | ocsort_center_gate_bodies | ocsort_center_gate_bodies |  | ocsort_center_gate_bodies: OC-SORT: центр-гейт (тіла) | Детектор → Трекінг |
| configuration | NoWheelSpinBox | ocsort_delta_t | ocsort_delta_t |  | ocsort_delta_t: OC-SORT: delta t | Детектор → Трекінг |
| configuration | QComboBox | ocsort_asso_func | ocsort_asso_func | iou / giou / ciou / diou / ct_dist | ocsort_asso_func: OC-SORT: функція асоціації | Детектор → Трекінг |
| configuration | NoWheelDoubleSpinBox | ocsort_inertia | ocsort_inertia |  | ocsort_inertia: OC-SORT: інерція | Детектор → Трекінг |
| configuration | QCheckBox | ocsort_use_byte | ocsort_use_byte |  | ocsort_use_byte: OC-SORT: BYTE | Детектор → Трекінг |
| configuration | QPushButton |  |  | Скинути розділ | reset one parameter section to defaults | Детектор → «Скинути розділ» |
| configuration | NoWheelDoubleSpinBox | alert_cooldown_s | alert_cooldown_s |  | alert_cooldown_s: Пауза між тривогами (с) | Детектор → Тривога та вивід |
| configuration | NoWheelDoubleSpinBox | alert_dedup_iou | alert_dedup_iou |  | alert_dedup_iou: Дедуплікація тривог: IoU | Детектор → Тривога та вивід |
| configuration | NoWheelSpinBox | event_ring_frames | event_ring_frames |  | event_ring_frames: Скриншоти подій: буфер кадрів | Детектор → Тривога та вивід |
| configuration | NoWheelSpinBox | event_best_window_ms | event_best_window_ms |  | event_best_window_ms: Скриншоти подій: вибір кращого кадру | Детектор → Тривога та вивід |
| configuration | NoWheelSpinBox | event_jpeg_quality | event_jpeg_quality |  | event_jpeg_quality: Скриншоти подій: якість JPEG | Детектор → Тривога та вивід |
| configuration | NoWheelDoubleSpinBox | event_crop_margin | event_crop_margin |  | event_crop_margin: Скриншоти подій: поле обрізки | Детектор → Тривога та вивід |
| configuration | NoWheelSpinBox | event_crop_min_px | event_crop_min_px |  | event_crop_min_px: Скриншоти подій: мінімальний розмір обрізки | Детектор → Тривога та вивід |
| configuration | NoWheelSpinBox | alarm_volume_pct | alarm_volume_pct |  | alarm_volume_pct: Гучність тривоги | Детектор → Тривога та вивід |
| configuration | QCheckBox | alarm_muted | alarm_muted |  | alarm_muted: Вимкнути звук тривоги | Детектор → Тривога та вивід |
| configuration | QPushButton | alarm_test_button |  | Тест звуку | play the alarm sound for 2 s | Детектор → тривога → «Тест звуку» |
| configuration | QPushButton |  |  | Скинути розділ | reset one parameter section to defaults | Детектор → «Скинути розділ» |
| configuration | NoWheelSpinBox | analysis_max_stride | analysis_max_stride |  | analysis_max_stride: Пропуск кадрів аналізу: найбільший крок | Детектор → Продуктивність і діагностика |
| selection | QComboBox | source_type_combo |  | Веб-камера / Відеофайл / IP-камери і робот | start form: input source (webcam / video file / RTSP) | Стартове вікно: «Веб-камера» / «Відеофайл» / «IP-камери і робот» |
| selection | QComboBox | ip_profile_combo |  | без робота, лише камери | S10 U2 start form: the robot profile of the IP mode (or cameras only) | Стартове вікно → «Робот» |
| selection | QComboBox | algorithm_combo |  | MOG2 / GSOC / SuBSENSE | start form: background-subtraction algorithm | Детектор → алгоритм |
| selection | QComboBox | processing_mode_combo | processing_max_dimension | Швидко · до 320 px / Збалансовано · до 640 px / Повна роздільність джерела | start form: processing_max_dimension (320 / 640 / full) | Детектор → розмір обробки |
| selection | QPushButton | choose_setup_button |  | Почати | start form: open the configuration page | Стартове вікно → «Почати» |
| configuration | VideoCanvas | canvas |  |  | video: ROI drawing (double-click, drag, right-click), boxes, HUD | Керування → камери (подвійний клік лишається для ROI) |
| window | QShortcut R | roi_shortcut |  |  | key R: ROI edit mode on / off | Детектор → ROI (у IP-режимі R = «Готовність», див. docs/ui_inventory.md) |
| window | QShortcut R | readiness_shortcut |  |  | S10 U4: key R in the IP window: the readiness side panel (the robot process' check) | Керування → «Готовність» (R) |

## Що план S10 не згадує (знайдено в U0)

1. **Копіювання полів перетягуванням** від підпису до підпису (Ctrl+C) — є в сьогоднішній боковій панелі; лишається
   в Детекторі й Налаштуваннях (той самий механізм).
2. **Клавіша R**: сьогодні R = режим редагування ROI, а за планом (U4) R = «Готовність». Пропозиція: у IP-режимі
   R = «Готовність», ROI — подвійним кліком і кнопкою в Детекторі; у класичному вікні R лишається для ROI.
3. **Алгоритм і розмір обробки** вибираються на стартовому екрані. План: «стартове вікно вибирає лише джерело».
   Рішення U2: для веб-камери й відеофайлу вони лишаються на старті (потоки без змін); у IP-режимі вони в Детекторі.
4. **Рядок метрик у заголовку** (кадри/с захоплення, показу, обробки; затримка показу й тривоги; пропуски; биті кадри;
   етапи; «мін. рух») — у плані лише «зрозумілі метрики» Детектора (U8). До U8 рядок переходить у вкладку Детектор
   без змін.
5. **Чип стану** (ГОТОВО / НАЖИВО / ...), рядок стану, лічильник кадрів, кількість регіонів, лічильник подій — у
   плані немає; переходять у Детектор, стан детекції — у верхню панель.
6. **Банер тривоги** з номерами треків — верхня панель «Тривога» + банер над камерою детектора (Керування).
7. **Позначка «ЗВУК ТРИВОГИ ВИМКНЕНО»** у рядку стану — верхня панель «Тривога».
8. **Попередження про викинуті знімки подій** і шлях до папки сесії — Детектор → події (U8).
9. **Мережевий рядок RTSP** (відставання, перепідключення) — HUD камери та верхня панель «Відео».
10. **Перевірка GStreamer** (вибір недоступний, поки триває) — Налаштування → Відео.
11. **`--weak-link` / `--sub-url`** у app.py — у додатку B їх немає; за рішенням користувача `--rtsp` відкриває
    IP-режим із камерою на сеанс (HD = --rtsp, SD = --sub-url, показ SD при --weak-link).
12. **Тест звуку тривоги**, гучність, вимкнення звуку — Детектор → тривога (U8); у плані лише «alarm».
13. **`-nl / --no-loop`** у app.py розбирається, але ніде не використовується (відеофайл і так проходить один раз).
    Місце в UI не потрібне, поки ключ нічого не робить; у реєстрі покриття — Налаштування → Вивід.
