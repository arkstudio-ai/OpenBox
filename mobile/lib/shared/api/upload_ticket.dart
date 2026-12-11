import 'dart:async';

import 'package:dio/dio.dart';

/// Runs what follows opening an upload ticket (`POST /api/assets`): the PUT
/// to object storage, then `/complete`. If any of it fails, the ticket is
/// deleted, best effort, before the error goes on: an unconfirmed ticket
/// holds one of the person's open uploads (`OPEN_UPLOAD_CAP` in
/// backend/assets/uploads.py) until its link expires six hours later, and
/// enough of them refuse every upload, voice messages included, with 429.
/// [options] carries the request's workspace scope where the caller has one.
/// Mirrors web `discardTicketOnFailure` (frontend-v2 shared/api/assets.ts).
Future<T> discardTicketOnFailure<T>(
  Dio dio,
  String ticketId,
  Future<T> Function() steps, {
  Options? options,
}) async {
  try {
    return await steps();
  } catch (_) {
    unawaited(
      dio
          .delete<dynamic>(
            '/api/assets/${Uri.encodeComponent(ticketId)}',
            options: options,
          )
          .then<void>((_) {}, onError: (Object _) {}),
    );
    rethrow;
  }
}
